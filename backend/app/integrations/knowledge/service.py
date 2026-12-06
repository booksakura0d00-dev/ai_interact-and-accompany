"""知识服务：一次检索的完整链路。

    query → provider 链（知乎检索 → 演示资料降级）→ 去重/同域限流/截断
          → 通俗摘要（逐句可溯源）→ 风险提示 → 证据与缺失状态

对外返回一个 dict（envelope），不抛异常，方便 Person 1 / Person 4 直接透传：

成功::

    {"ok": true, "request_id", "query", "mode", "degraded",
     "results": [{title, url, snippet, ...}], "count", "no_results",
     "summary": {text, display, kind, basis_ids, sentences} | null,
     "risk": {level, categories, notice},
     "coverage": {domain_count, domains, multi_source},
     "evidence": {provider, empty_reason, missing, trace},
     "notices": [...], "cache_hit", "elapsed_ms", "retrieved_at"}

失败::

    {"ok": false, "request_id", "query",
     "error": {code, message, hint, retryable, http_status}, ...}

"没有结果" 是成功的一种（``ok: true`` + ``results: []`` + 提示），只有通道异常才是 ``ok: false``；
这样前端可以区分"查不到"和"服务坏了"。
"""

from __future__ import annotations

import asyncio
import copy
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from . import safety
from .config import Settings
from .errors import INVALID_ARGUMENT, NO_PROVIDER, NOT_CONFIGURED, KnowledgeError
from .models import SearchOutcome
from .providers import CuratedProvider, ZhihuSearchProvider
from .providers.base import BaseProvider
from .ranking import domain_of, postprocess
from .relevance import rank_zhihu, requested_topic_names, zhihu_query
from .telemetry import trace_provider
from .summarize import SummaryLLM, build_summary
from .text import clean_text

_CN_TZ = timezone(timedelta(hours=8))
_MAX_QUERY_CHARS = 2000
_CACHE_MAX_ENTRIES = 128
_UNSET = object()

_NO_RESULT_NOTICE = "没有找到和这个问题相关的内容。可以换个说法再问一次；我不会编造来源。"
_SUMMARY_MISSING_NOTICE = "未能生成可靠摘要，请直接查看下面来源的原文。"


class KnowledgeService:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        primary: BaseProvider | None = None,
        fallback: BaseProvider | None | object = _UNSET,
        llm: SummaryLLM | None = None,
        clock=time.monotonic,
    ) -> None:
        self.settings = settings or Settings.from_env()
        self.llm = llm
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}

        if primary is None and fallback is _UNSET:
            # 生产路径：按 KNOWLEDGE_MODE 组装通道
            primary, fallback = self._build_default_providers()
        elif fallback is _UNSET:
            # 显式注入通道时不隐式追加降级通道，避免调用方以为自己关掉了降级
            fallback = None
        self.primary: BaseProvider | None = primary
        self.fallback: BaseProvider | None = fallback  # type: ignore[assignment]

    # ---- provider 组装 ----
    def _build_default_providers(self) -> tuple[BaseProvider | None, BaseProvider | None]:
        mode = self.settings.mode
        zhihu: BaseProvider = ZhihuSearchProvider(self.settings)
        curated: BaseProvider = CuratedProvider(self.settings)
        if mode == "curated":
            return curated, None
        if mode == "zhihu":
            return zhihu, None
        return zhihu, curated  # auto：有凭证走站内检索，任何通道故障降级到演示资料

    def _providers(self) -> list[BaseProvider]:
        return [item for item in (self.primary, self.fallback) if item is not None]

    # ---- 主入口 ----
    def search(self, query: str, limit: int | None = None, request_id: str | None = None) -> dict[str, Any]:
        return asyncio.run(self.search_async(query, limit, request_id))

    async def search_async(self, query: str, limit: int | None = None, request_id: str | None = None) -> dict[str, Any]:
        request_id = request_id or uuid.uuid4().hex[:12]
        started = time.perf_counter()
        query_text = clean_text(query)

        try:
            if not query_text:
                raise KnowledgeError(INVALID_ARGUMENT, "query 不能为空")
            if len(query_text) > _MAX_QUERY_CHARS:
                raise KnowledgeError(INVALID_ARGUMENT, f"query 过长（上限 {_MAX_QUERY_CHARS} 字）")
            try:
                limit_value = self.settings.clamp_limit(limit)
            except ValueError as exc:
                raise KnowledgeError(INVALID_ARGUMENT, str(exc)) from None
            providers = self._providers()
            if not providers:
                raise KnowledgeError(NO_PROVIDER, "没有可用的检索通道")
        except KnowledgeError as exc:
            return self._error_envelope(request_id, query_text, exc, started)

        cache_key = (query_text, limit_value)
        cached = self._cache_get(cache_key)
        if cached is not None:
            payload = copy.deepcopy(cached)
            payload["request_id"] = request_id
            payload["cache_hit"] = True
            payload["elapsed_ms"] = self._elapsed_ms(started)
            payload["retrieved_at"] = self._now_iso()
            with trace_provider(payload["mode"], self.settings.mode, "cache") as trace:
                trace.outcome = "cache_hit"
            return payload

        # ---- provider 链 ----
        outcome: SearchOutcome | None = None
        used: BaseProvider | None = None
        errors: list[KnowledgeError] = []
        for index, provider in enumerate(providers):
            try:
                if isinstance(provider, ZhihuSearchProvider):
                    outbound_query, candidate_limit = zhihu_query(query_text, limit_value)
                    outcome = await provider.search_async(outbound_query, candidate_limit)
                else:
                    transport = "local" if isinstance(provider, CuratedProvider) else "injected"
                    with trace_provider(provider.name, self.settings.mode, transport) as trace:
                        outcome = await provider.search_async(query_text, limit_value)
                        trace.outcome = "ok" if outcome.sources else "empty"
                used = provider
                degraded = index > 0
                break
            except KnowledgeError as exc:
                errors.append(exc)
                is_last = index == len(providers) - 1
                if not exc.fallback_allowed or is_last:
                    return self._error_envelope(
                        request_id,
                        query_text,
                        exc,
                        started,
                        attempts=[item.to_public() for item in errors],
                    )
                continue

        if outcome is None or used is None:  # pragma: no cover - 循环内已处理
            fallback_error = errors[-1] if errors else KnowledgeError(NO_PROVIDER, "检索通道均不可用")
            return self._error_envelope(request_id, query_text, fallback_error, started)

        # ---- 后处理 ----
        ranking = rank_zhihu(outcome.sources, query_text, limit_value) if used.kind == "zhihu" else None
        sources = ranking.sources if ranking else postprocess(outcome.sources, limit=limit_value)
        risk = safety.assess(query_text)
        summary = build_summary(query_text, sources, llm=self.llm) if sources else None

        notices: list[str] = []
        if outcome.notice:
            notices.append(outcome.notice)
        if ranking and ranking.coverage_notice:
            notices.append(ranking.coverage_notice)
        if degraded and errors:
            first = errors[0]
            if first.code == NOT_CONFIGURED:
                notices.append(
                    "未配置知乎 Access Secret，本次使用团队整理的演示资料；"
                    "配置 ZHIHU_ACCESS_SECRET 后即可检索知乎站内内容。"
                )
            else:
                notices.append(
                    "知乎检索暂不可用，已改为查询团队整理的演示资料。"
                )
        curated_excerpts = []
        curated_coverage: set[str] = set()
        guides_by_scope: dict[tuple[str, str], set[str]] = {}
        for index, source in enumerate(sources, 1):
            if source.extra.get("guide"):
                curated_excerpts.append({"source_index": index, "text": source.snippet})
                applicability = source.extra["applicability"]
                for topic in applicability.get("covers", []):
                    curated_coverage.add(topic)
                    guide_key = (topic, applicability["scope"])
                    guides_by_scope.setdefault(guide_key, set()).add(source.snippet)
        if any(len(guides) > 1 for guides in guides_by_scope.values()):
            notices.append("同一适用范围有不同操作说明，请核对各条原文和设备版本。")
        requested_topics = requested_topic_names(query_text)
        curated_missing = [topic for topic in requested_topics if topic not in curated_coverage] if curated_coverage else []
        if curated_missing:
            notices.append(f"本地资料未覆盖{'、'.join(curated_missing)}的操作。")
        if not sources:
            notices.append(_NO_RESULT_NOTICE)
        elif summary is None:
            notices.append(_SUMMARY_MISSING_NOTICE)

        missing: list[str] = []
        if not sources:
            missing.append("no_matching_sources")
        if degraded:
            missing.append("zhihu_live_search")
        if sources and summary is None:
            missing.append("readable_summary")

        evidence = {
            "provider": used.name,
            "provider_kind": used.kind,
            "empty_reason": outcome.empty_reason,
            "missing": missing,
            "trace": outcome.trace,
        }

        domains = sorted({domain_of(item.url) for item in sources if domain_of(item.url)})
        payload: dict[str, Any] = {
            "ok": True,
            "request_id": request_id,
            "query": query_text,
            "mode": used.name,
            "provider_kind": used.kind,
            "degraded": degraded,
            "results": [item.to_public() for item in sources],
            "count": len(sources),
            "no_results": not sources,
            "summary": summary,
            "risk": risk.to_public(),
            "coverage": {
                "domain_count": len(domains),
                "domains": domains,
                "multi_source": len(domains) >= 2,
            },
            "evidence": evidence,
            "notices": notices,
            "missing_topics": ranking.missing_topics if ranking else curated_missing,
            "partial_excerpts": [excerpt.model_dump() for excerpt in ranking.partial_excerpts] if ranking else curated_excerpts,
            "cache_hit": False,
            "elapsed_ms": self._elapsed_ms(started),
            "retrieved_at": self._now_iso(),
        }
        self._cache_put(cache_key, payload)
        return payload

    # ---- 辅助接口 ----
    def health(self) -> dict[str, Any]:
        providers = []
        for provider in self._providers():
            info = provider.describe()
            info["configured"] = bool(
                self.settings.zhihu_configured if provider.kind == "zhihu" else True
            )
            providers.append(info)
        return {
            "ok": True,
            "service": "knowledge",
            "providers": providers,
            "settings": self.settings.redacted(),
        }

    def curated_sources(self) -> list[dict[str, Any]]:
        provider = next((item for item in self._providers() if item.kind == "curated"), None)
        if provider is None:
            provider = CuratedProvider(self.settings)
        if not isinstance(provider, CuratedProvider):  # pragma: no cover - 防御
            return []
        return [source.to_public() | {"keywords": list(source.keywords)} for source in provider.load()]

    # ---- 缓存 ----
    def _cache_get(self, key: tuple[str, int]) -> dict[str, Any] | None:
        ttl = int(self.settings.cache_ttl_s)
        if ttl <= 0:
            return None
        now = self._clock()
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            expires_at, payload = entry
            if expires_at <= now:
                self._cache.pop(key, None)
                return None
            return payload

    def _cache_put(self, key: tuple[str, int], payload: dict[str, Any]) -> None:
        ttl = int(self.settings.cache_ttl_s)
        if ttl <= 0:
            return
        stored = {
            field: payload[field]
            for field in (
                "ok",
                "query",
                "mode",
                "provider_kind",
                "degraded",
                "results",
                "count",
                "no_results",
                "summary",
                "risk",
                "coverage",
                "evidence",
                "notices",
                "missing_topics",
                "partial_excerpts",
            )
            if field in payload
        }
        with self._lock:
            if len(self._cache) >= _CACHE_MAX_ENTRIES:
                for stale_key in list(self._cache)[: _CACHE_MAX_ENTRIES // 4]:
                    self._cache.pop(stale_key, None)
            self._cache[key] = (self._clock() + ttl, stored)

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    # ---- envelope 辅助 ----
    @staticmethod
    def _now_iso() -> str:
        return datetime.now(_CN_TZ).isoformat(timespec="seconds")

    @staticmethod
    def _elapsed_ms(started: float) -> int:
        return int((time.perf_counter() - started) * 1000)

    def _error_envelope(
        self,
        request_id: str,
        query_text: str,
        error: KnowledgeError,
        started: float,
        attempts: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "request_id": request_id,
            "query": query_text,
            "error": error.to_public(),
            "notices": [error.hint] if error.hint else [],
            "cache_hit": False,
            "elapsed_ms": self._elapsed_ms(started),
            "retrieved_at": self._now_iso(),
        }
        if attempts and len(attempts) > 1:
            payload["attempts"] = attempts
        return payload


def create_service(**kwargs: Any) -> KnowledgeService:
    """便捷工厂，供 server / cli 使用。"""
    return KnowledgeService(**kwargs)

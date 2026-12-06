"""知乎知识服务：把检索引擎接到团队契约（`app/schemas/knowledge.py`）上。

契约要点（见 `docs/interfaces.md` 的「Person 3：知识模块」）：

- 成功：`KnowledgeResult(results=[...])`，真实来源必须带 http(s) 链接、`is_mock=False`
- 无结果：`results=[]` + `message`，不抛异常
- 通道不可用：抛 `AppError`（`KNOWLEDGE_UNAVAILABLE` / `KNOWLEDGE_TIMEOUT`），
  **不能伪装成空结果**；错误文案里不能带上游响应正文或密钥

大模型通俗回答仍由 `LLM.answer` 负责；本模块只保证"来源真实、可核查、字段完整"。
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import ValidationError

from app.core.errors import AppError

from .config import Settings
from .models import CURATED_LABEL, SOURCE_TYPE_CURATED, ZHIHU_LABEL, source_display_name
from .service import KnowledgeService
from app.schemas.knowledge import KnowledgeQuery, KnowledgeResult, Source

_NO_RESULT_MESSAGE = "没有找到相关资料。"
_MAX_MESSAGE_CHARS = 2000
_MAX_NOTICES = 2

# 引擎内部错误码 -> (对外 code, 对外文案, HTTP 状态, 可重试)
_ERROR_MAP: dict[str, tuple[str, str, int, bool]] = {
    "INVALID_ARGUMENT": ("VALIDATION_ERROR", "请补充要查的资料名称或换个说法。", 422, False),
    "AUTH_FAILED": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务暂时不可用（访问凭据无效），请联系维护者检查配置。",
        503,
        False,
    ),
    "RATE_LIMITED": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务当前被限流，请稍后重试。",
        503,
        True,
    ),
    "QUOTA_EXHAUSTED": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务今日额度已用完，请稍后重试。",
        503,
        False,
    ),
    "UPSTREAM_TIMEOUT": ("KNOWLEDGE_TIMEOUT", "资料查询超时，请稍后重试。", 504, True),
    "NETWORK_ERROR": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务网络不可达，请稍后重试。",
        503,
        True,
    ),
    "UPSTREAM_ERROR": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务暂时不可用，请稍后重试。",
        503,
        True,
    ),
    "UPSTREAM_REJECTED": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务拒绝了这次查询，请换个问法再试。",
        503,
        False,
    ),
    "NOT_CONFIGURED": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务未配置访问凭据，请联系维护者。",
        503,
        False,
    ),
    "NO_PROVIDER": ("KNOWLEDGE_UNAVAILABLE", "知识检索服务暂时不可用。", 503, False),
}
_FALLBACK_ERROR = ("KNOWLEDGE_UNAVAILABLE", "知识检索服务暂时不可用。", 503, True)


def source_publisher_name(display_name: str) -> str:
    """Strip known display prefixes for metadata comparison only."""
    label, separator, publisher = display_name.partition("·")
    if label.strip() in {CURATED_LABEL, ZHIHU_LABEL}:
        return publisher.strip() if separator else ""
    return display_name.strip()


def _source_name(item: dict[str, Any]) -> str:
    publisher = str(item.get("publisher") or "").strip()
    return source_display_name(item.get("source_type") or "", publisher)


class ZhihuKnowledgeService:
    """实现 `app.integrations.knowledge.base.KnowledgeService` 协议。"""

    def __init__(
        self,
        service: KnowledgeService | None = None,
        settings: Settings | None = None,
    ) -> None:
        config = settings or getattr(service, "settings", None) or Settings.from_env()
        self.settings = config
        self._service = service or KnowledgeService(config)

    async def search(self, request: KnowledgeQuery) -> KnowledgeResult:
        if isinstance(self._service, KnowledgeService):
            payload = await self._service.search_async(request.query, request.limit)
        else:
            payload = await asyncio.to_thread(self._service.search, request.query, request.limit)
        if not payload.get("ok"):
            error = payload.get("error") or {}
            code = str(error.get("code") or "")
            mapped = _ERROR_MAP.get(code, _FALLBACK_ERROR)
            raise AppError(mapped[0], mapped[1], mapped[2], mapped[3])

        results: list[Source] = []
        source_indices = {}
        for original_index, item in enumerate(payload.get("results") or [], 1):
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip()
            snippet = str(item.get("snippet") or "").strip()
            # 契约要求真实来源必须有 http(s) 链接；缺链接的宁可丢掉，也不造假。
            if not title or not snippet or not url:
                continue
            try:
                source = Source(
                    title=title, snippet=snippet, source_name=_source_name(item), url=url,
                    is_mock=self.settings.curated_marks_mock and item.get("source_type") == SOURCE_TYPE_CURATED,
                )
            except ValidationError:
                continue
            results.append(source)
            source_indices[original_index] = len(results)
            if len(results) >= min(request.limit, 10):
                break

        notices = [str(note) for note in (payload.get("notices") or []) if note][:_MAX_NOTICES]
        message = " ".join(notices)[:_MAX_MESSAGE_CHARS] if notices else None
        if not results and (message is None or "没有找到" not in message):
            message = " ".join(filter(None, (_NO_RESULT_MESSAGE, message)))[:_MAX_MESSAGE_CHARS]

        is_mock = bool(self.settings.curated_marks_mock and payload.get("provider_kind") == "curated")
        provider_kind = payload.get("provider_kind")
        return KnowledgeResult(
            results=results, is_mock=is_mock, message=message,
            provider_kind=provider_kind if provider_kind in {"zhihu", "curated"} else None,
            cache_hit=payload.get("cache_hit") is True,
            missing_topics=payload.get("missing_topics", []),
            partial_excerpts=[
                {**excerpt, "source_index": source_indices[excerpt["source_index"]]}
                for excerpt in payload.get("partial_excerpts", [])
                if excerpt["source_index"] in source_indices
            ],
        )

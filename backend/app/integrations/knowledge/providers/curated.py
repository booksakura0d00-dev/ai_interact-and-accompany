"""演示资料通道（离线、无需凭证）。

用途：接口不可用、额度耗尽或无凭证时保证演示不中断。每条资料都经过人工核验，
带原始链接、发布机构和核验状态；对外展示时必须标注"团队整理的演示资料，
非实时知乎检索结果"，不得与站内检索结果混称。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..config import Settings
from ..errors import NO_PROVIDER, KnowledgeError
from ..models import SOURCE_TYPE_CURATED, SearchOutcome, Source
from ..ranking import rank_by_relevance
from ..text import clean_text, truncate
from .base import BaseProvider

CURATED_NOTICE = (
    "本次结果来自团队整理的演示资料（链接已人工核验），不是实时知乎检索结果，"
    "也没有混入任何模型生成的链接或出处。"
)

_SNIPPET_LIMIT = 200
_EVENT_DETAILS = re.compile(r"什么时候|哪天|何时|几点|具体时间|在哪举办|何处举办|几号")


class CuratedProvider(BaseProvider):
    name = "curated_demo"
    kind = "curated"

    def __init__(self, settings: Settings) -> None:
        self.path: Path = Path(settings.curated_path)
        self._mtime: float | None = None
        self._sources: list[Source] = []

    def load(self) -> list[Source]:
        """读取并缓存资料清单；文件变化时自动重载。"""
        try:
            mtime = self.path.stat().st_mtime
        except OSError as exc:
            raise KnowledgeError(
                NO_PROVIDER,
                f"演示资料文件不可读：{self.path}",
                hint="确认 KNOWLEDGE_CURATED_PATH 指向 backend/knowledge/data/curated_sources.json。",
                detail={"reason": str(exc)},
            ) from None
        if self._mtime == mtime and self._sources:
            return self._sources
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise KnowledgeError(
                NO_PROVIDER,
                "演示资料文件不是合法 JSON",
                detail={"reason": str(exc)},
            ) from None
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise KnowledgeError(NO_PROVIDER, "演示资料文件缺少 items 数组")

        sources = [source for source in (self._to_source(item) for item in items) if source is not None]
        self._sources = sources
        self._mtime = mtime
        return sources

    def search(self, query: str, limit: int) -> SearchOutcome:
        sources = self.load()
        eligible = [source for source in sources if self._applies(source, query)]
        kept = rank_by_relevance(eligible, query)
        verified = [source for source in kept if source.extra.get("guide")]
        if verified:
            # Avoid combining an evidenced menu route with unrelated legacy background material.
            kept = verified
        if not kept:
            return SearchOutcome(
                sources=[],
                empty_reason="演示资料库中没有与该问题匹配的条目",
                notice=CURATED_NOTICE,
                provider=self.name,
                trace={"curated_total": len(sources), "matched": 0},
            )
        return SearchOutcome(
            sources=kept[:limit],
            notice=CURATED_NOTICE,
            provider=self.name,
            trace={"curated_total": len(sources), "matched": len(kept)},
        )

    @staticmethod
    def _applies(source: Source, raw_query: str) -> bool:
        scope = source.extra.get("applicability", {})
        if not scope:
            return True
        query = clean_text(raw_query).casefold()
        for group in ("aliases", "features", "qualifiers"):
            options = scope.get(group, [])
            if options and not any(term.casefold() in query for term in options):
                return False
        if scope.get("historical") and _EVENT_DETAILS.search(query):
            return False
        system = scope.get("system")
        if system:
            label = r"(?:harmonyos|鸿蒙)" if system == "harmonyos" else re.escape(system)
            version = re.search(label + r"\s*(\d{1,2}(?:\.\d{1,2})?)", query)
            if version:
                wanted = version[1]
                if not any(wanted == item or item.startswith(wanted + ".") for item in scope["versions"]):
                    return False
        return True

    @staticmethod
    def _to_source(item: Any) -> Source | None:
        if not isinstance(item, dict):
            return None
        title = clean_text(item.get("title"))
        url = str(item.get("url") or "").strip()
        snippet = truncate(clean_text(item.get("snippet")), _SNIPPET_LIMIT)
        if not title or not url.startswith("http"):
            return None
        keywords = item.get("keywords") or []
        if not isinstance(keywords, list):
            keywords = []
        verification = item.get("verification") if isinstance(item.get("verification"), dict) else {}
        scope = item.get("applicability")
        if not isinstance(scope, dict):
            scope = {}
        guide = ""
        if scope and verification.get("http_status") == 200 and verification.get("snippet_matched") is True:
            scope_label = clean_text(scope.get("scope"))
            summary = clean_text(item.get("plain_summary"))
            if scope_label and summary:
                guide = truncate(f"适用范围：{scope_label}。{summary}", _SNIPPET_LIMIT)
        return Source(
            id=str(item.get("id") or f"curated-{abs(hash(url)) % (10**10)}"),
            title=title,
            url=url,
            snippet=guide or snippet,
            publisher=clean_text(item.get("publisher")),
            published_at=(str(item["published_at"]).strip() or None) if item.get("published_at") else None,
            source_type=SOURCE_TYPE_CURATED,
            authority=int(item.get("authority") or 0),
            keywords=tuple(clean_text(word) for word in keywords if clean_text(word)),
            extra={
                "verification": verification,
                "topic": clean_text(item.get("topic")),
                "applicability": scope,
                "guide": guide,
            },
        )

    def describe(self) -> dict[str, Any]:
        info = super().describe()
        try:
            info["total"] = len(self.load())
        except KnowledgeError:
            info["total"] = 0
        info["path"] = str(self.path)
        return info

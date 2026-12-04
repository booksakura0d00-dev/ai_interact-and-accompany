"""演示资料通道（离线、无需凭证）。

用途：接口不可用、额度耗尽或无凭证时保证演示不中断。每条资料都经过人工核验，
带原始链接、发布机构和核验状态；对外展示时必须标注"团队整理的演示资料，
非实时知乎检索结果"，不得与站内检索结果混称。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..config import Settings
from ..errors import NO_PROVIDER, KnowledgeError
from ..models import SOURCE_TYPE_CURATED, SearchOutcome, Source
from ..ranking import has_strong_evidence, rank_by_relevance, relevance
from ..text import clean_text, query_tokens, truncate
from .base import BaseProvider

CURATED_NOTICE = (
    "本次结果来自团队整理的演示资料（链接已人工核验），不是实时知乎检索结果，"
    "也没有混入任何模型生成的链接或出处。"
)

# 低于该分数视为答非所问，宁可返回空列表也不硬凑（对应 ranking.relevance 的量纲）
_MIN_RELEVANCE = 1.0
_SNIPPET_LIMIT = 200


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
        tokens = query_tokens(query)
        ranked = rank_by_relevance(sources, query)
        kept = [
            item
            for item in ranked
            if has_strong_evidence(item, tokens) and relevance(item, tokens, query) >= _MIN_RELEVANCE
        ]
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
        return Source(
            id=str(item.get("id") or f"curated-{abs(hash(url)) % (10**10)}"),
            title=title,
            url=url,
            snippet=snippet,
            publisher=clean_text(item.get("publisher")),
            published_at=(str(item["published_at"]).strip() or None) if item.get("published_at") else None,
            source_type=SOURCE_TYPE_CURATED,
            authority=int(item.get("authority") or 0),
            keywords=tuple(clean_text(word) for word in keywords if clean_text(word)),
            extra={
                "verification": verification,
                "topic": clean_text(item.get("topic")),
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

"""来源筛选与排序：去重、同域限流、相关性打分。

设计取舍：知乎搜索接口本身已按相关性排序（``RankingScore``），因此对站内结果只做
结构性清理，不重排；演示资料是团队自己整理的，需要按关键词相关性召回并按分数排序。

演示资料要求标题或主题字段有明确命中。常见词和摘要只能辅助排序，
不能单独让资料通过召回门槛。
"""

from __future__ import annotations

from urllib.parse import unquote_plus, urlsplit, urlunsplit

from app.schemas.knowledge import source_url_parts

from .models import Source
from .text import clean_text, query_tokens

_AUTHORITY_BONUS = {4: 0.6, 3: 0.4, 2: 0.15, 1: 0.0}
_MIN_CURATED_RELEVANCE = 2.0
_WEAK_TOKENS = frozenset({
    "通知", "活动", "信息", "办理", "查询", "怎么", "如何", "相关", "安排", "改造",
    "社区", "健康", "讲座", "老年", "年人",
})


def domain_of(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def canonical_url(url: str | None) -> str | None:
    """Use a validated identity key while preserving the original link for display."""
    if not isinstance(url, str):
        return None
    try:
        parts = source_url_parts(url)
    except ValueError:
        return None
    query = "&".join(
        parameter for parameter in parts.query.split("&")
        if not unquote_plus(parameter.partition("=")[0]).lower().startswith("utm_")
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", query, ""))


def rank_by_relevance(sources: list[Source], raw_query: str) -> list[Source]:
    query = clean_text(raw_query).lower()
    tokens = query_tokens(query)
    meaningful = {token for token in tokens - _WEAK_TOKENS if len(token) >= 2}
    ranked: list[tuple[float, Source]] = []
    for source in sources:
        topic = source.extra.get("topic") or ""
        terms = [term.strip().lower() for term in (topic, *source.keywords) if term.strip()]
        title_tokens = query_tokens(source.title)
        topic_tokens = query_tokens(" ".join(terms))
        topic_hits = meaningful & (title_tokens | topic_tokens)
        exact_topic = any(term in query and meaningful & query_tokens(term) for term in terms)

        # 同一个二元组在标题和关键词里重复出现时，只计一次主题证据。
        primary = len(topic_hits) + 2 * exact_topic
        if primary < _MIN_CURATED_RELEVANCE:
            continue

        weak_hits = (tokens & _WEAK_TOKENS) & (title_tokens | topic_tokens)
        snippet_hits = meaningful & query_tokens(source.snippet)
        score = (
            primary
            + 0.25 * min(len(meaningful & topic_tokens), 3)
            + 0.15 * min(len(snippet_hits), 3)
            + 0.1 * min(len(weak_hits), 3)
            + _AUTHORITY_BONUS.get(source.authority, 0.0)
        )
        ranked.append((score, source))
    ranked.sort(key=lambda row: row[0], reverse=True)
    return [source for _, source in ranked]


def dedupe(sources: list[Source]) -> list[Source]:
    """Keep the first valid original link for each source URL."""
    seen_urls: set[str] = set()
    kept: list[Source] = []
    for item in sources:
        url_key = canonical_url(item.url)
        if url_key is None or url_key in seen_urls:
            continue
        seen_urls.add(url_key)
        kept.append(item)
    return kept


def cap_per_domain(sources: list[Source], max_per_domain: int = 2) -> list[Source]:
    """同一站点最多保留 N 条，避免一个站点占满列表。"""
    counts: dict[str, int] = {}
    kept: list[Source] = []
    for item in sources:
        key = domain_of(item.url) or "unknown"
        if counts.get(key, 0) >= max_per_domain:
            continue
        counts[key] = counts.get(key, 0) + 1
        kept.append(item)
    return kept


def postprocess(sources: list[Source], *, limit: int, max_per_domain: int = 2) -> list[Source]:
    return cap_per_domain(dedupe(sources), max_per_domain)[:limit]

"""来源筛选与排序：去重、同域限流、相关性打分。

设计取舍：知乎搜索接口本身已按相关性排序（``RankingScore``），因此对站内结果只做
结构性清理，不重排；演示资料是团队自己整理的，需要按关键词相关性召回并按分数排序。

演示资料的召回要求"强证据"：标题命中至少 1 个、或关键词命中至少 2 个。
只有摘要里擦到一两个词、仅靠机构权威分凑分的条目会被丢掉——宁可返回空列表，
也不给老人一条答非所问的链接。
"""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

from .models import Source
from .text import clean_text, query_tokens

_AUTHORITY_BONUS = {4: 0.6, 3: 0.4, 2: 0.15, 1: 0.0}


def domain_of(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def canonical_url(url: str) -> str:
    """去重用的规范化 URL：忽略大小写主机、片段和末尾斜杠。

    注意：**只用于去重**，返回给前端的 ``url`` 保持原始字符串（知乎链接带
    ``utm_medium=openapi_platform`` 溯源参数，不得剥离）。
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    host = (parts.hostname or "").lower()
    netloc = host
    if parts.port:
        netloc = f"{host}:{parts.port}"
    path = parts.path.rstrip("/") or "/"
    scheme = "https" if parts.scheme in {"http", "https"} else parts.scheme
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def match_counts(source: Source, tokens: set[str]) -> tuple[int, int, int]:
    """返回 (标题命中数, 关键词命中数, 摘要命中数)。"""
    title_hits = len(tokens & query_tokens(source.title))
    keyword_tokens = query_tokens(" ".join(source.keywords)) if source.keywords else set()
    keyword_hits = len(tokens & keyword_tokens)
    snippet_hits = len(tokens & query_tokens(source.snippet))
    return title_hits, keyword_hits, snippet_hits


def relevance(source: Source, tokens: set[str], raw_query: str) -> float:
    """相关性分数，量纲固定：单项命中权重 标题 1.0（≤3）、关键词 0.8（≤3）、摘要 0.3（≤4）。

    另外：整句问法出现在标题/关键词里 +2.0；某个关键词是问句的子串 +1.2；
    权威等级 +0~0.6。分数本身不可解释给用户，只用于召回与排序。
    """
    title_hits, keyword_hits, snippet_hits = match_counts(source, tokens)
    score = 1.0 * min(title_hits, 3) + 0.8 * min(keyword_hits, 3) + 0.3 * min(snippet_hits, 4)

    needle = clean_text(raw_query).lower()
    haystack = f"{source.title} {' '.join(source.keywords)}".lower()
    if len(needle) >= 2 and needle in haystack:
        score += 2.0
    for keyword in source.keywords:
        phrase = keyword.strip().lower()
        if len(phrase) >= 2 and phrase in needle:
            score += 1.2
            break

    score += _AUTHORITY_BONUS.get(int(source.authority or 0), 0.0)
    return round(score, 4)


def has_strong_evidence(source: Source, tokens: set[str]) -> bool:
    title_hits, keyword_hits, _ = match_counts(source, tokens)
    return title_hits >= 1 or keyword_hits >= 2


def rank_by_relevance(sources: list[Source], raw_query: str) -> list[Source]:
    tokens = query_tokens(raw_query)
    scored = [(relevance(item, tokens, raw_query), index, item) for index, item in enumerate(sources)]
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [item for _, _, item in scored]


def dedupe(sources: list[Source]) -> list[Source]:
    """同一 URL 或同一标题只保留第一条（上游更靠前/分数更高）。"""
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    kept: list[Source] = []
    for item in sources:
        url_key = canonical_url(item.url)
        title_key = clean_text(item.title).lower()
        if url_key and url_key in seen_urls:
            continue
        if title_key and title_key in seen_titles:
            continue
        seen_urls.add(url_key)
        seen_titles.add(title_key)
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

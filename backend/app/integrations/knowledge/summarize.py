"""通俗摘要。

原则：**只摘录，不改写**。每个摘要句都能指回具体的来源 id，前端可以逐句显示出处；
无法摘出可靠句子时返回 ``None``，宁可让用户直接看来源，也不生成可能失真的内容。

外部 LLM 摘要通过 ``llm`` 参数注入（Person 1 提供），注入后会校验引用 id 是否真实存在；
校验失败或抛异常时自动退回摘录式摘要。
"""

from __future__ import annotations

from typing import Any, Callable, Iterable

from .models import Source
from .text import (
    clean_text,
    ensure_period,
    overlap_ratio,
    query_tokens,
    split_sentences,
    strip_parentheses,
)

SummaryLLM = Callable[..., dict[str, Any]]


def _extract_candidates(query: str, sources: Iterable[Source]) -> list[tuple[float, int, str, str]]:
    tokens = query_tokens(query)
    candidates: list[tuple[float, int, str, str]] = []
    for index, source in enumerate(sources):
        for position, raw in enumerate(split_sentences(source.snippet)):
            sentence = clean_text(raw)
            if len(sentence) < 8:
                continue
            sentence = strip_parentheses(sentence)
            if len(sentence) < 8:
                continue
            if sentence.endswith("…"):
                continue  # 被截断的半句不进摘要，避免"…。"这种残句
            overlap = overlap_ratio(tokens, query_tokens(sentence))
            # 与问题毫无交集的句子绝不进摘要，避免"答非所问"
            if overlap <= 0:
                continue
            score = overlap + 0.6 / (position + 1)  # 摘要首句更可能是主旨
            score -= max(0, len(sentence) - 45) / 120  # 过长句子略降权
            candidates.append((round(score, 4), index, sentence, source.id))
    candidates.sort(key=lambda row: (-row[0], row[1], row[3]))
    return candidates


def _pick(candidates: list[tuple[float, int, str, str]], *, max_sentences: int, max_chars: int):
    chosen: list[tuple[float, int, str, str]] = []
    chosen_tokens: set[str] = set()
    total = 0
    for candidate in candidates:
        _, _, sentence, _ = candidate
        sentence_tokens = query_tokens(sentence)
        if overlap_ratio(chosen_tokens, sentence_tokens) > 0.6:
            continue  # 语义重复的句子只留一句
        if chosen and total + len(sentence) > max_chars:
            continue
        chosen.append(candidate)
        chosen_tokens |= sentence_tokens
        total += len(sentence)
        if len(chosen) >= max_sentences:
            break
    return chosen


def _first_sentence(source: Source) -> str | None:
    for raw in split_sentences(source.snippet):
        sentence = strip_parentheses(clean_text(raw))
        if len(sentence) >= 8:
            return sentence
    return None


def build_summary(
    query: str,
    sources: list[Source],
    *,
    max_sentences: int = 2,
    max_chars: int = 120,
    llm: SummaryLLM | None = None,
) -> dict[str, Any] | None:
    """返回 ``{"text","display","kind","basis_ids","sentences"}``；无可用内容时返回 None。

    摘要只从**第一条来源**里取句，保证"简单说"这一段讲的是同一件事；
    需要展开时用户再看下面的其他来源。取不到句子时退回该来源的首句原文。
    """
    if not sources:
        return None

    if llm is not None:
        summary = _try_llm_summary(query, sources, llm, max_chars=max_chars)
        if summary is not None:
            return summary

    top = sources[0]
    candidates = _extract_candidates(query, [top])
    chosen = _pick(candidates, max_sentences=max_sentences, max_chars=max_chars)
    if not chosen:
        fallback = _first_sentence(top)
        if fallback is None:
            return None
        chosen = [(0.0, 0, fallback, top.id)]

    sentences = [ensure_period(sentence) for _, _, sentence, _ in chosen]
    text = "".join(sentences)
    basis_ids: list[str] = []
    for _, _, _, source_id in chosen:
        if source_id not in basis_ids:
            basis_ids.append(source_id)
    return {
        "text": text,
        "display": "简单说：" + text,
        "kind": "extractive",
        "basis_ids": basis_ids,
        "sentences": [
            {"text": ensure_period(sentence), "source_id": source_id}
            for _, _, sentence, source_id in chosen
        ],
    }


def _try_llm_summary(
    query: str,
    sources: list[Source],
    llm: SummaryLLM,
    *,
    max_chars: int,
) -> dict[str, Any] | None:
    try:
        raw = llm(query=query, sources=sources, max_chars=max_chars)
    except Exception:  # noqa: BLE001 - 任何 LLM 故障都必须退回摘录式摘要
        return None
    if not isinstance(raw, dict):
        return None
    text = clean_text(raw.get("text") or raw.get("summary") or "")
    if len(text) < 8:
        return None
    valid_ids = {source.id for source in sources}
    raw_ids = raw.get("basis_ids") or []
    if not isinstance(raw_ids, (list, tuple)):
        return None
    basis_ids = [str(item) for item in raw_ids if str(item) in valid_ids]
    if not basis_ids:
        return None  # 没有可核查出处的摘要不采用
    text = text if len(text) <= max_chars else text[:max_chars]
    return {
        "text": text,
        "display": text if text.startswith("简单说") else "简单说：" + text,
        "kind": "llm",
        "basis_ids": basis_ids,
        "sentences": [{"text": text, "source_id": basis_ids[0]}],
    }

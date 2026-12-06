"""中文文本处理小工具（不引入分词依赖）。

只做三件事：清洗上游文本、切句、算粗粒度相关性。
"""

from __future__ import annotations

import html
import re
from typing import Iterable

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\r\f\v\u3000]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_PAREN_RE = re.compile(r"[（(][^（）()]{0,60}[）)]")

_SENT_END_FULL = "。！？!?"
_SENT_END_ALL = "。！？!?；;"


def clean_text(raw: object) -> str:
    """去 HTML 标签与实体、压缩空白。上游摘要可能带 ``<em>`` 高亮标签。"""
    if raw is None:
        return ""
    text = _TAG_RE.sub("", str(raw))
    text = html.unescape(text)
    text = text.replace("\u3000", " ")
    text = re.sub(r"[ \t]*\n[ \t]*", "\n", text)
    text = _WS_RE.sub(" ", text)
    return text.strip()


def split_sentences(text: str, *, min_len: int = 4, split_semicolon: bool = False) -> list[str]:
    """按中文句末标点切句，保留标点；过短的碎片丢弃。"""
    enders = _SENT_END_ALL if split_semicolon else _SENT_END_FULL
    out: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in enders:
            piece = buf.strip()
            if len(piece) >= min_len:
                out.append(piece)
            buf = ""
    piece = buf.strip()
    if len(piece) >= min_len:
        out.append(piece)
    return out


def strip_parentheses(text: str) -> str:
    """去掉括号补充说明，让句子更短、更适合老人阅读。"""
    return _PAREN_RE.sub("", text).strip()


def one_line(text: str) -> str:
    """把换行、连续空白压成单个空格，用于展示型字段（snippet）。"""
    return re.sub(r"\s+", " ", text).strip()


def query_tokens(text: str) -> set[str]:
    """中文字符二元组 + 英文/数字词，用作相关性打分。"""
    lowered = clean_text(text).lower()
    tokens: set[str] = set()
    for run in _CJK_RE.findall(lowered):
        if len(run) == 1:
            tokens.add(run)
        else:
            for i in range(len(run) - 1):
                tokens.add(run[i : i + 2])
    for word in _WORD_RE.findall(lowered):
        if len(word) >= 2:
            tokens.add(word)
    return tokens


def overlap_ratio(a: Iterable[str], b: Iterable[str]) -> float:
    """以较短集合为分母的重合率，0-1。"""
    set_a, set_b = set(a), set(b)
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / max(1, min(len(set_a), len(set_b)))


def truncate(text: str, limit: int, suffix: str = "…") -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip("，,、；; ") + suffix


def ensure_period(text: str) -> str:
    text = text.strip()
    if not text:
        return text
    return text if text[-1] in _SENT_END_ALL else text + "。"

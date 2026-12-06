"""Render safe partial answers using only approved source excerpts."""
import re

from app.schemas.knowledge import KnowledgeResult, SourceExcerpt

_IPHONE = re.compile(r"(?<![A-Za-z])iPhone(?![A-Za-z])|苹果手机", re.I)
_OTHER_PHONE = re.compile(r"安卓|\bAndroid\b", re.I)
_MAX_EXCERPTS = 3


def selectable_excerpts(evidence: KnowledgeResult) -> list[SourceExcerpt]:
    rows = []
    seen = set()
    for excerpt in evidence.partial_excerpts:
        source = evidence.results[excerpt.source_index - 1] if excerpt.source_index <= len(evidence.results) else None
        if source is None or source.is_mock or excerpt.text not in source.snippet or excerpt.text in seen:
            continue
        if _IPHONE.search(source.title) and not _OTHER_PHONE.search(source.title) and _OTHER_PHONE.search(excerpt.text):
            continue
        rows.append(excerpt)
        seen.add(excerpt.text)
        if len(rows) == _MAX_EXCERPTS:
            break
    return rows


def render_partial_answer(evidence: KnowledgeResult, excerpts: list[SourceExcerpt]) -> str:
    missing = "、".join(evidence.missing_topics)
    notice = f"目前只找到部分相关资料。当前资料未提供{missing}的可靠操作步骤。" if missing else ""
    if evidence.provider_kind == "curated":
        lines = [f"{excerpt.text}（来源 {excerpt.source_index}）" for excerpt in excerpts]
        if not lines:
            lines.append("请打开下面的资料，核对具体适用范围。")
        return "\n\n".join(lines + ([notice] if notice else []))
    if not excerpts:
        return f"{notice}\n\n您可以打开下方来源查看已找到的资料。"
    titles = [evidence.results[excerpt.source_index - 1].title for excerpt in excerpts]
    iphone_only = all(_IPHONE.search(title) and not _OTHER_PHONE.search(title) for title in titles)
    scope = "以下步骤适用于 iPhone。" if iphone_only else "请先确认资料中的手机型号是否与您的设备一致。"
    lines = [f"{i}. {excerpt.text}（来源 {excerpt.source_index}）" for i, excerpt in enumerate(excerpts, 1)]
    return f"{scope}\n\n" + "\n".join(lines) + f"\n\n{notice}"

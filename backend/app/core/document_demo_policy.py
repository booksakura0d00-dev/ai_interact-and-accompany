"""Closed synthetic demo boundary, not consent or a general-purpose PII detector.

Only exact server-owned document content and questions can leave the process.
Assistant history is projected to fixed text, never trusted because it is an LLM output.
The original session history remains untouched.
"""
from app.core.errors import AppError
from app.core.document_sources import DEMO_SOURCE, DEMO_TITLE, DEMO_TEXT

DEMO_QUESTIONS = frozenset({
    "几点开始？", "在什么地方？", "需要带什么？", "怎么报名？", "报名截止时间是什么？", "活动收费吗？",
})
DEMO_OPERATIONS = {"summarize": "请概括所选资料。", "extract": "请提取所选资料的重要信息。"}
DEMO_HISTORY_REPLY = "上一轮已根据同一份模拟通知处理；本轮仍须以提供的固定原文为依据。"


def disabled():
    return AppError("DOCUMENT_REAL_DATA_DISABLED",
        "真实资料外发尚未开放；外部模型仅接受内置模拟通知和预设联调问题，请参阅资料 API 联调说明。", 422)


def approved_demo_history(view, selected_documents, operation, question, history):
    selected = set(selected_documents)
    docs = tuple(d for d in view.documents if d.ref in selected)
    if not docs or any(
        d.source != DEMO_SOURCE or d.title != DEMO_TITLE or d.raw_text != DEMO_TEXT
        or d.title_is_generated or d.completeness != "full" or d.revision_relations
        for d in docs
    ):
        raise disabled()
    if operation in DEMO_OPERATIONS:
        if question is not None:
            raise disabled()
    elif operation not in {"ask", "explain"} or question not in DEMO_QUESTIONS:
        raise disabled()
    allowed_history = DEMO_QUESTIONS | frozenset(DEMO_OPERATIONS.values())
    if any(t["role"] not in {"user", "assistant"} or
           (t["role"] == "user" and t["content"] not in allowed_history) for t in history):
        raise disabled()
    # Keep the sequence of reviewed questions. Do not export arbitrary earlier
    # assistant text (including content generated while the app ran in Mock mode).
    return tuple({"role": t["role"], "content": t["content"] if t["role"] == "user" else DEMO_HISTORY_REPLY}
                 for t in history)

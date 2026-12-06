import re
from app.schemas.chat import Message
from app.schemas.intent import IntentCategory, IntentResult
from app.schemas.knowledge import KnowledgeResult
from app.core.corrections import resolve_correction


class MockLLM:
    """确定性的规则替身，仅用于联调；不代表真实模型的理解能力。"""
    is_mock = True

    async def analyze(self, text: str, history: list[Message], last_query: str | None) -> IntentResult:
        if last_query and text != last_query:
            correction = resolve_correction(text, last_query)
            if correction.kind == "replace":
                text = correction.text
            elif correction.kind == "partial" and not any(word in text for word in ("那个", "那個", "昨天说的", "不知道怎么说")):
                # Mock 只拼接明确补充，不能声称理解任意自然语言纠错。
                if any(word in text for word in ("不是", "改成", "改为", "改到", "换成")):
                    return IntentResult(category=IntentCategory.unclear, summary="需要明确修改条件", confidence=.2,
                        needs_confirmation=True, clarification_question="请用“不是原条件，是新条件”告诉我具体要改哪一项。")
                text = (last_query + "；补充条件：" + text)[:2000]
        compact = re.sub(r"[\s，。！？、…,.!?]", "", text)
        vague = len(compact) < 4 or any(w in compact for w in ("那个", "那個", "那个东西", "昨天说的", "不知道怎么说")) or compact in {"帮我查一下", "帮我看看", "我想问", "我想知道"}
        if vague:
            return IntentResult(
                category=IntentCategory.unclear, summary="需要确认您想了解的内容", confidence=.35,
                needs_confirmation=True, query=last_query,
                clarification_question=(f"您想继续了解“{last_query[:200]}”吗？如果不是，请告诉我想问的事情。" if last_query else "您想了解哪件事？可以说一个名称，或者再补充几个字。"),
            )
        if any(w in compact for w in ("帮我预约", "帮我办理", "替我", "帮我买", "报名", "打开")):
            category = IntentCategory.service
        elif any(w in compact for w in ("查", "通知", "时间", "天气", "几点", "在哪里")):
            category = IntentCategory.information
        else:
            category = IntentCategory.knowledge
        return IntentResult(category=category, summary=text, confidence=.9, query=text)

    async def answer(self, query: str, evidence: KnowledgeResult) -> str:
        return "\n".join(source.snippet for source in evidence.results)

    async def understand_document(self, request):
        from app.core.llm.document_mock import mock_document_candidates
        from app.schemas.document_candidates import DocumentModelRequest
        return mock_document_candidates(DocumentModelRequest.model_validate(request.model_dump()))

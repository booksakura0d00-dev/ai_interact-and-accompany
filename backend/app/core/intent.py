from app.core.llm.base import LLMClient
from app.schemas.chat import Message
from app.schemas.intent import IntentCategory, IntentResult


class IntentAnalyzer:
    def __init__(self, llm: LLMClient, threshold: float):
        self.llm, self.threshold = llm, threshold

    async def analyze(self, text: str, history: list[Message], last_query: str | None) -> IntentResult:
        result = await self.llm.analyze(text, history, last_query)
        if result.category == IntentCategory.unclear or result.confidence < self.threshold or result.query is None:
            result.needs_confirmation = True
        if result.needs_confirmation and not result.clarification_question:
            result.clarification_question = (f"您是想了解“{result.query[:200]}”吗？" if result.query else "请再补充一下，您想了解哪件事？")
        if not result.needs_confirmation:
            result.clarification_question = None
        return result

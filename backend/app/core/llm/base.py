from typing import Protocol
from app.schemas.chat import Message
from app.schemas.intent import IntentResult
from app.schemas.knowledge import KnowledgeResult


class LLMClient(Protocol):
    is_mock: bool

    async def analyze(self, text: str, history: list[Message], last_query: str | None) -> IntentResult: ...

    async def answer(self, query: str, evidence: KnowledgeResult) -> str: ...

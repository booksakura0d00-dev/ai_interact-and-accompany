from typing import Protocol
from app.schemas.chat import Message
from app.schemas.intent import IntentResult
from app.schemas.knowledge import KnowledgeResult
from app.schemas.document_candidates import DocumentModelRequest, DocumentCandidates


class LLMClient(Protocol):
    is_mock: bool

    async def analyze(self, text: str, history: list[Message], last_query: str | None) -> IntentResult: ...

    async def answer(self, query: str, evidence: KnowledgeResult) -> str: ...

    async def understand_document(self, request: DocumentModelRequest) -> DocumentCandidates: ...

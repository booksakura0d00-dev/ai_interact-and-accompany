from typing import Protocol
from app.schemas.knowledge import KnowledgeQuery, KnowledgeResult


class KnowledgeService(Protocol):
    async def search(self, request: KnowledgeQuery) -> KnowledgeResult:
        """无结果返回空 results；不可用抛 AppError，不能伪装为空结果。"""
        ...

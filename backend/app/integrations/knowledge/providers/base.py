"""provider 抽象：一个 provider 负责一个检索通道。

约定：
- ``search`` 成功时返回 :class:`SearchOutcome`（可能是空列表，空列表不等于错误）；
- 失败时抛 :class:`KnowledgeError`，由 service 决定是否降级。
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import Any

from ..models import SearchOutcome


class BaseProvider(ABC):
    name: str = "base"
    kind: str = "unknown"

    @abstractmethod
    def search(self, query: str, limit: int) -> SearchOutcome:
        """检索并返回结果；空结果用 ``SearchOutcome([])`` 表示。"""

    async def search_async(self, query: str, limit: int) -> SearchOutcome:
        return await asyncio.to_thread(self.search, query, limit)

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind}

"""知乎知识服务：把检索引擎接到团队契约（`app/schemas/knowledge.py`）上。

契约要点（见 `docs/interfaces.md` 的「Person 3：知识模块」）：

- 成功：`KnowledgeResult(results=[...])`，真实来源必须带 http(s) 链接、`is_mock=False`
- 无结果：`results=[]` + `message`，不抛异常
- 通道不可用：抛 `AppError`（`KNOWLEDGE_UNAVAILABLE` / `KNOWLEDGE_TIMEOUT`），
  **不能伪装成空结果**；错误文案里不能带上游响应正文或密钥

大模型通俗回答仍由 `LLM.answer` 负责；本模块只保证"来源真实、可核查、字段完整"。
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.core.errors import AppError

from .config import Settings
from .service import KnowledgeService
from app.schemas.knowledge import KnowledgeQuery, KnowledgeResult, Source

_NO_RESULT_MESSAGE = "没有找到相关资料。"
_MAX_MESSAGE_CHARS = 2000
_MAX_NOTICES = 2

# 引擎内部错误码 -> (对外 code, 对外文案, HTTP 状态, 可重试)
_ERROR_MAP: dict[str, tuple[str, str, int, bool]] = {
    "AUTH_FAILED": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务暂时不可用（访问凭据无效），请联系维护者检查配置。",
        503,
        False,
    ),
    "RATE_LIMITED": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务当前被限流，请稍后重试。",
        503,
        True,
    ),
    "QUOTA_EXHAUSTED": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务今日额度已用完，请稍后重试。",
        503,
        False,
    ),
    "UPSTREAM_TIMEOUT": ("KNOWLEDGE_TIMEOUT", "资料查询超时，请稍后重试。", 504, True),
    "NETWORK_ERROR": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务网络不可达，请稍后重试。",
        503,
        True,
    ),
    "UPSTREAM_ERROR": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务暂时不可用，请稍后重试。",
        503,
        True,
    ),
    "UPSTREAM_REJECTED": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务拒绝了这次查询，请换个问法再试。",
        503,
        False,
    ),
    "NOT_CONFIGURED": (
        "KNOWLEDGE_UNAVAILABLE",
        "知识检索服务未配置访问凭据，请联系维护者。",
        503,
        False,
    ),
    "NO_PROVIDER": ("KNOWLEDGE_UNAVAILABLE", "知识检索服务暂时不可用。", 503, False),
}
_FALLBACK_ERROR = ("KNOWLEDGE_UNAVAILABLE", "知识检索服务暂时不可用。", 503, True)


def _source_name(item: dict[str, Any]) -> str:
    publisher = str(item.get("publisher") or "").strip()
    if item.get("source_type") == "curated_demo":
        return f"演示资料（非实时知乎）· {publisher}" if publisher else "演示资料（非实时知乎）"
    return f"知乎站内 · {publisher}" if publisher else "知乎站内"


class ZhihuKnowledgeService:
    """实现 `app.integrations.knowledge.base.KnowledgeService` 协议。"""

    def __init__(
        self,
        service: KnowledgeService | None = None,
        settings: Settings | None = None,
    ) -> None:
        config = settings or Settings.from_env()
        self.settings = config
        self._service = service or KnowledgeService(config)

    async def search(self, request: KnowledgeQuery) -> KnowledgeResult:
        # 引擎是同步的（urllib），放到线程里跑，避免阻塞事件循环。
        payload = await asyncio.to_thread(self._service.search, request.query, request.limit)
        if not payload.get("ok"):
            error = payload.get("error") or {}
            code = str(error.get("code") or "")
            mapped = _ERROR_MAP.get(code, _FALLBACK_ERROR)
            raise AppError(mapped[0], mapped[1], mapped[2], mapped[3])

        results: list[Source] = []
        for item in payload.get("results") or []:
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip()
            snippet = str(item.get("snippet") or "").strip()
            # 契约要求真实来源必须有 http(s) 链接；缺链接的宁可丢掉，也不造假。
            if not title or not snippet or not url.startswith(("http://", "https://")):
                continue
            results.append(
                Source(
                    title=title,
                    snippet=snippet,
                    source_name=_source_name(item),
                    url=url,
                    is_mock=False,
                )
            )
            if len(results) >= min(request.limit, 10):
                break

        notices = [str(note) for note in (payload.get("notices") or []) if note][:_MAX_NOTICES]
        message = " ".join(notices)[:_MAX_MESSAGE_CHARS] if notices else None
        if not results and message is None:
            message = _NO_RESULT_MESSAGE

        is_mock = bool(self.settings.curated_marks_mock and payload.get("provider_kind") == "curated")
        return KnowledgeResult(results=results, is_mock=is_mock, message=message)

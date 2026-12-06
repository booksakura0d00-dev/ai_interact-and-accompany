"""Bounded, process-local registry for an optional chat idempotency key."""
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from time import monotonic

from app.core.errors import AppError
from app.schemas.chat import ChatRequest, ChatResponse


@dataclass
class Entry:
    fingerprint: str
    expires_at: float | None = None  # None means an owner is still processing the request.
    response: ChatResponse | None = None


class ChatIdempotency:
    def __init__(self, ttl_seconds: float, max_entries: int, *, clock=monotonic):
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.clock = clock
        self._entries: dict[str, Entry] = {}
        self._lock = Lock()

    def claim(self, key: str, request: ChatRequest) -> ChatResponse | None:
        fingerprint = sha256(request.model_dump_json().encode("utf-8")).hexdigest()
        with self._lock:
            now = self.clock()
            for expired in [k for k, v in self._entries.items() if v.expires_at is not None and v.expires_at <= now]:
                del self._entries[expired]
            entry = self._entries.get(key)
            if entry is not None:
                if entry.fingerprint != fingerprint:
                    raise AppError("IDEMPOTENCY_CONFLICT", "该请求标识已用于其他问题或会话，请明确重新发起。", 409)
                if entry.expires_at is None:
                    raise AppError("IDEMPOTENCY_IN_PROGRESS", "原请求还在处理中，请稍后使用原请求查看结果。", 409, True)
                if entry.response is None:
                    raise AppError("IDEMPOTENCY_UNCERTAIN", "暂时无法确认原请求的结果。如需再次生成，请明确重新发起。", 409)
                return entry.response.model_copy(deep=True)
            if len(self._entries) >= self.max_entries:
                raise AppError("IDEMPOTENCY_CAPACITY", "正在保留近期请求结果，请稍后再试。", 503, True)
            self._entries[key] = Entry(fingerprint)
            return None

    def finish(self, key: str, response: ChatResponse | None = None) -> None:
        with self._lock:
            entry = self._entries[key]
            entry.response = response.model_copy(deep=True) if response is not None else None
            entry.expires_at = self.clock() + self.ttl_seconds

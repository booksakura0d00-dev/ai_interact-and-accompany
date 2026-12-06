"""Wall-clock deadlines and metadata-only telemetry for a chat turn."""
import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
import re
from time import perf_counter
from uuid import uuid4

from app.core.errors import AppError


logger = logging.getLogger("uvicorn.error.chat")
correlation_id: ContextVar[str | None] = ContextVar("chat_correlation_id", default=None)
active_stage: ContextVar["StageTrace | None"] = ContextVar("chat_stage_trace", default=None)


@dataclass
class StageTrace:
    stage: str
    model: str
    started: float = field(default_factory=perf_counter)
    budget_seconds: float | None = None
    http_status: int | None = None
    exception_type: str | None = None
    response_received: bool = False
    request_bytes: int = 0
    response_bytes: int = 0

    def log(self) -> None:
        # Log only an identifier-shaped model name; never configuration URLs or payloads.
        model = self.model if re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", self.model) else "unknown"
        logger.info(json.dumps({
            "correlation_id": correlation_id.get() or str(uuid4()),
            "stage": self.stage,
            "elapsed_ms": round((perf_counter() - self.started) * 1000, 2),
            "model": model,
            "http_status": self.http_status,
            "exception_type": self.exception_type,
            "response_received": self.response_received,
            "request_bytes": self.request_bytes,
            "response_bytes": self.response_bytes,
            "retry_count": 0,
        }))


_STAGE_ERRORS = {
    "intent": ("CHAT_INTENT_TIMEOUT", "理解问题用时过长，请稍后再试。"),
    "knowledge": ("KNOWLEDGE_TIMEOUT", "资料查询超时，请稍后重试。"),
    "answer": ("CHAT_ANSWER_TIMEOUT", "整理回答用时过长，请稍后再试。"),
}


def turn_timeout() -> AppError:
    return AppError("CHAT_TURN_TIMEOUT", "本次对话处理超时，请稍后再试。", 504, True)


class TurnBudget:
    def __init__(self, seconds: float, model: str, tasks: set[asyncio.Task]):
        self.deadline = perf_counter() + seconds
        self.model = model
        self.tasks = tasks

    def check(self) -> None:
        if perf_counter() >= self.deadline:
            raise turn_timeout()

    def _finished(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def run(self, name, seconds, operation):
        trace = StageTrace(name, self.model)
        stage_deadline = trace.started + seconds
        expires = min(self.deadline, stage_deadline)
        whole_turn = self.deadline <= stage_deadline
        token = active_stage.set(trace)
        task = None
        try:
            remaining = expires - perf_counter()
            if remaining > 0:
                trace.budget_seconds = remaining
                # Only external work runs in the child. A late result never owns the session transaction.
                task = asyncio.create_task(operation())
                self.tasks.add(task)
                task.add_done_callback(self._finished)
                done, _ = await asyncio.wait({task}, timeout=remaining)
                if done and perf_counter() < expires:
                    return task.result()

            trace.exception_type = "TurnDeadlineExceeded" if whole_turn else "StageDeadlineExceeded"
            if whole_turn:
                raise turn_timeout()
            code, message = _STAGE_ERRORS[name]
            raise AppError(code, message, 504, True)
        except BaseException as exc:
            trace.exception_type = trace.exception_type or type(exc).__name__
            raise
        finally:
            if task is not None and not task.done():
                task.cancel()
            active_stage.reset(token)
            trace.log()

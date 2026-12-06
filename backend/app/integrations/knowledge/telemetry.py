"""Metadata-only records for each retrieval channel and cache hit."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging
from time import perf_counter
from uuid import uuid4

from app.core.chat_lifecycle import active_stage, correlation_id

from .errors import UPSTREAM_TIMEOUT, KnowledgeError

_ERROR_CODES = {
    "AUTH_FAILED", "INVALID_ARGUMENT", "NETWORK_ERROR", "NOT_CONFIGURED", "NO_PROVIDER",
    "QUOTA_EXHAUSTED", "RATE_LIMITED", "UPSTREAM_ERROR", "UPSTREAM_REJECTED", UPSTREAM_TIMEOUT,
}

logger = logging.getLogger("uvicorn.error.knowledge")


@dataclass
class ProviderTrace:
    target_host: str | None = None
    target_path: str | None = None
    upstream_http_status: int | None = None
    request_bytes: int = 0
    response_bytes: int = 0
    retry_count: int = 0
    outcome: str = "ok"
    error_code: str | None = None

    def begin_attempt(self, retry_count: int) -> None:
        self.retry_count = retry_count
        self.upstream_http_status = None
        self.request_bytes = 0
        self.response_bytes = 0


active_provider_trace: ContextVar[ProviderTrace | None] = ContextVar("knowledge_provider_trace", default=None)


class _HideProviderUrl(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # HTTPX's INFO record includes the full URL, including Query.
        return active_provider_trace.get() is None


logging.getLogger("httpx").addFilter(_HideProviderUrl())


@contextmanager
def trace_provider(name: str, mode: str, transport: str):
    trace = ProviderTrace()
    started = perf_counter()
    started_correlation = correlation_id.get() or str(uuid4())
    token = active_provider_trace.set(trace)
    try:
        yield trace
    except KnowledgeError as error:
        trace.outcome = "timeout" if error.code == UPSTREAM_TIMEOUT else "error"
        trace.error_code = error.code if error.code in _ERROR_CODES else "UNEXPECTED_ERROR"
        raise
    except asyncio.CancelledError:
        stage = active_stage.get()
        deadline = stage and stage.exception_type in {"StageDeadlineExceeded", "TurnDeadlineExceeded"}
        trace.outcome = "timeout" if deadline else "cancelled"
        trace.error_code = stage.exception_type if deadline else "CancelledError"
        raise
    except Exception:
        trace.outcome = "error"
        trace.error_code = "UNEXPECTED_ERROR"
        raise
    finally:
        active_provider_trace.reset(token)
        logger.info(json.dumps({
            "provider_name": name if name in {"zhihu_search", "curated_demo", "mock_knowledge"} else "custom",
            "provider_mode": mode if mode in {"zhihu", "curated", "auto", "mock"} else "custom",
            "transport": transport,
            "target_host": trace.target_host,
            "target_path": trace.target_path,
            "upstream_http_status": trace.upstream_http_status,
            "response_received": trace.upstream_http_status is not None,
            "elapsed_ms": round((perf_counter() - started) * 1000, 2),
            "request_bytes": trace.request_bytes,
            "response_bytes": trace.response_bytes,
            "retry_count": trace.retry_count,
            "correlation_id": started_correlation,
            "outcome": trace.outcome,
            "error_code": trace.error_code,
        }))

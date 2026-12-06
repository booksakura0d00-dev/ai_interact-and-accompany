import asyncio
from contextlib import contextmanager
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Header, Request
from app.core.chat_lifecycle import StageTrace, correlation_id
from app.core.errors import AppError
from app.schemas.chat import ChatRequest, ChatResponse, ConfirmRequest
from app.schemas.common import ErrorDetail, ErrorResponse

router = APIRouter(prefix="/api/v1", responses={code: {"model": ErrorResponse} for code in (404, 409, 422, 500, 502, 503, 504)})


@contextmanager
def trace_turn(payload, model):
    token = correlation_id.set(str(uuid4()))
    trace = StageTrace("turn", model, request_bytes=len(payload.model_dump_json().encode("utf-8")))
    try:
        yield trace
    except AppError as error:
        trace.http_status = error.status_code
        trace.exception_type = {
            "CHAT_TURN_TIMEOUT": "TurnDeadlineExceeded",
            "CHAT_INTENT_TIMEOUT": "StageDeadlineExceeded",
            "CHAT_ANSWER_TIMEOUT": "StageDeadlineExceeded",
        }.get(error.code, type(error).__name__)
        trace.response_received = True
        envelope = ErrorResponse(error=ErrorDetail(code=error.code, message=error.message, retryable=error.retryable))
        trace.response_bytes = len(envelope.model_dump_json().encode("utf-8"))
        raise
    except asyncio.CancelledError:
        trace.exception_type = "CancelledError"
        raise
    except Exception as error:
        trace.http_status = 500
        trace.exception_type = type(error).__name__
        trace.response_received = True
        raise
    finally:
        trace.log()
        correlation_id.reset(token)


def record_success(trace, response: ChatResponse) -> ChatResponse:
    trace.http_status = 200
    trace.response_received = True
    trace.response_bytes = len(response.model_dump_json().encode("utf-8"))
    return response


@router.post("/chat", response_model=ChatResponse)
async def chat(
    payload: ChatRequest,
    request: Request,
    idempotency_key: Annotated[str | None, Header(
        alias="Idempotency-Key", pattern=r"^[A-Za-z0-9._~:-]{1,128}$",
    )] = None,
):
    dialogue = request.app.state.dialogue
    with trace_turn(payload, dialogue.log_model) as trace:
        if idempotency_key is None:
            return record_success(trace, await dialogue.chat(payload))

        registry = request.app.state.chat_idempotency
        cached = registry.claim(idempotency_key, payload)
        if cached is not None:
            return record_success(trace, cached)

        response = None
        try:
            response = await dialogue.chat(payload)
        finally:
            # Errors and cancelled owners remain terminal; replays must not start another turn.
            registry.finish(idempotency_key, response)
        return record_success(trace, response)


@router.post("/confirm", response_model=ChatResponse)
async def confirm(payload: ConfirmRequest, request: Request):
    dialogue = request.app.state.dialogue
    with trace_turn(payload, dialogue.log_model) as trace:
        return record_success(trace, await dialogue.confirm(payload))

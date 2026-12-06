from math import ceil

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

router = APIRouter()


@router.get("/", include_in_schema=False)
async def index():
    return RedirectResponse(url="/docs")


@router.get("/health")
async def health(request: Request):
    settings = request.app.state.settings
    return {
        "status": "ok", "version": "0.1.0", "llm_mode": settings.llm_mode,
        "session_storage": "memory_single_worker",
        "chat_frontend_timeout_ms": ceil(settings.chat_frontend_timeout_seconds * 1000),
        "chat_idempotency_ttl_ms": ceil(settings.chat_idempotency_ttl_seconds * 1000),
    }

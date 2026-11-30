from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

router = APIRouter()


@router.get("/", include_in_schema=False)
async def index():
    return RedirectResponse(url="/docs")


@router.get("/health")
async def health(request: Request):
    return {"status": "ok", "version": "0.1.0", "llm_mode": request.app.state.settings.llm_mode, "session_storage": "memory_single_worker"}

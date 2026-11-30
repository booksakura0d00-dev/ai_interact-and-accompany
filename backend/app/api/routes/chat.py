from fastapi import APIRouter, Request
from app.schemas.chat import ChatRequest, ChatResponse, ConfirmRequest
from app.schemas.common import ErrorResponse

router = APIRouter(prefix="/api/v1", responses={code: {"model": ErrorResponse} for code in (404, 409, 422, 500, 502, 503, 504)})


@router.post("/chat", response_model=ChatResponse)
async def chat(payload: ChatRequest, request: Request):
    return await request.app.state.dialogue.chat(payload)


@router.post("/confirm", response_model=ChatResponse)
async def confirm(payload: ConfirmRequest, request: Request):
    return await request.app.state.dialogue.confirm(payload)

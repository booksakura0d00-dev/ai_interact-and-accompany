from uuid import UUID
from fastapi import APIRouter, Request
from app.core.errors import AppError
from app.schemas.common import ErrorResponse
from app.schemas.document import DocumentsRequest, DocumentLoadResponse, DocumentChatRequest, DocumentChatResponse, SnapshotView

router = APIRouter(prefix="/api/v1", responses={code: {"model": ErrorResponse} for code in (404, 409, 422, 500, 502, 503, 504)})


@router.post("/documents", response_model=DocumentLoadResponse)
async def load_documents(payload: DocumentsRequest, request: Request):
    return await request.app.state.documents.load(payload)


@router.post("/document-chat", response_model=DocumentChatResponse)
async def document_chat(payload: DocumentChatRequest, request: Request):
    return await request.app.state.documents.chat(payload)


@router.get("/document-snapshots/{snapshot_id}", response_model=SnapshotView)
async def document_snapshot(snapshot_id: UUID, session_id: UUID, request: Request):
    # User explicitly deferred fact_id/evidence_id query extensions.
    if set(request.query_params) != {"session_id"} or len(request.query_params.getlist("session_id")) != 1:
        raise AppError("VALIDATION_ERROR", "原文查询仅接受 session_id 参数。", 422)
    return request.app.state.documents.snapshot(session_id, snapshot_id)

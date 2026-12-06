"""Transactional document application service, separate from the legacy dialogue flow."""
import asyncio
from uuid import UUID
from pydantic import ValidationError
from app.config import Settings
from app.core.errors import AppError
from app.core.sessions import SessionStore
from app.core.document_context import DocumentContext, capacity_error, missing_snapshot
from app.core.document_processing import ingest_provided, ingest_document, make_snapshot, display, validate_result
from app.core.document_sources import DocumentKnowledgeService
from app.core.document_demo_policy import approved_demo_history, disabled
from app.core.information_understanding import InformationUnderstandingService
from app.schemas.knowledge import KnowledgeQuery
from app.schemas.document import (ProvidedDocumentsRequest, SearchDocumentsRequest, DocumentChatRequest,
    DocumentFetchResult, DocumentLoadResponse, DocumentChatResponse, DocumentTurn, SnapshotView)


class DocumentService:
    def __init__(self, settings: Settings, store: SessionStore, llm, source: DocumentKnowledgeService):
        self.settings, self.store, self.llm, self.source = settings, store, llm, source
        self.understanding = InformationUnderstandingService(llm)

    async def load(self, request: ProvidedDocumentsRequest | SearchDocumentsRequest) -> DocumentLoadResponse:
        with self.store.transaction(request.session_id) as session:
            context = session.document_context or DocumentContext()
            if len(context.snapshots) >= 2:
                raise capacity_error()
            failures, message, documents = (), "资料已载入；来源和完整性声明请分别核对。", []
            try:
                if isinstance(request, ProvidedDocumentsRequest):
                    documents = [ingest_provided(item) for item in request.documents]
                else:
                    try:
                        incoming = await asyncio.wait_for(self.source.fetch_documents(
                            KnowledgeQuery(query=request.query, limit=request.limit)), self.settings.integration_timeout_seconds)
                    except asyncio.TimeoutError:
                        raise AppError("KNOWLEDGE_TIMEOUT", "资料查询超时，请稍后重试。", 504, True) from None
                    fetch = DocumentFetchResult.model_validate(incoming.model_dump() if isinstance(incoming, DocumentFetchResult) else incoming)
                    if len(fetch.documents) > request.limit:
                        raise AppError("DOCUMENT_SOURCE_INVALID", "资料服务返回的数量超过约定限制。", 502)
                    failures, message = fetch.failures, fetch.message or "资料获取已完成。"
                    known = list(context.documents.values())
                    for item in fetch.documents:
                        # Stable upstream identity is provider-owned, never inferred from title.
                        identities = {d.document_id for d in known if (d.source.origin, d.source.source_id) == (item.source.origin, item.source.source_id)}
                        if len(identities) > 1:
                            raise AppError("DOCUMENT_SOURCE_INVALID", "资料来源标识不能唯一对应文档。", 502)
                        doc = ingest_document(item, document_id=next(iter(identities), None), known_documents=tuple(known))
                        documents.append(doc)
                        known.append(doc)
            except ValidationError:
                if isinstance(request, ProvidedDocumentsRequest):
                    raise AppError("DOCUMENT_INPUT_INVALID", "资料正文或段落超出约定，请检查后重新提供。", 422) from None
                raise AppError("DOCUMENT_SOURCE_INVALID", "资料内容或来源不符合约定，未保存。", 502) from None
            if not documents:
                # A domain failure can return a session ID, but never creates an empty
                # snapshot or mutates previous document selection/failure records.
                return DocumentLoadResponse(status="source_unavailable" if failures else "no_results",
                    session_id=session.id, snapshot_id=None, documents=(), failures=failures,
                    message=message, contains_mock_documents=False)
            bundle = make_snapshot(tuple(documents), session_id=session.id, failures=failures)
            context.add(bundle)
            session.document_context = context
            return DocumentLoadResponse(status="partial" if failures else "loaded", session_id=session.id,
                snapshot_id=bundle.snapshot.snapshot_id, documents=tuple(display(d) for d in documents), failures=failures,
                message=message, contains_mock_documents=any(d.source.is_mock for d in documents))

    async def chat(self, request: DocumentChatRequest) -> DocumentChatResponse:
        with self.store.transaction(request.session_id) as session:
            context = session.document_context
            if context is None:
                raise missing_snapshot()
            bundle = context.view(request.snapshot_id, session.id)
            if not set(request.selected_documents) <= set(bundle.snapshot.document_refs):
                raise AppError("DOCUMENT_EVIDENCE_INVALID", "所选资料不属于当前快照版本。", 422)
            context.select(request.snapshot_id, request.selected_documents)
            history = tuple({"role": t.role, "content": t.content} for t in context.history[-20:])
            synthetic_input = False
            # Model selection never grants consent to export arbitrary user data.
            if not self.llm.is_mock:
                if self.settings.document_llm_mode != "openai_compatible":
                    raise disabled()
                history = approved_demo_history(bundle, request.selected_documents, request.operation, request.question, history)
                synthetic_input = True
            try:
                result = await asyncio.wait_for(self.understanding.understand(bundle,
                    selected_documents=request.selected_documents, operation=request.operation,
                    question=request.question, history=history, synthetic_input=synthetic_input), self.settings.llm_timeout_seconds)
            except asyncio.TimeoutError:
                raise AppError("LLM_TIMEOUT", "资料理解响应较慢，请稍后重试。", 504, True) from None
            result = validate_result(result, bundle)
            question = request.question or {"summarize": "请概括所选资料。", "extract": "请提取所选资料的重要信息。"}[request.operation]
            answer = "\n".join(t.text for t in (result.answer or result.plain_summary)) or result.message
            if len(answer) > 2000:
                # Deterministic bounded history summary; raw documents/result are untouched.
                answer = "已按原文处理：" + "、".join(dict.fromkeys(f.label for f in result.important_facts)) + "。具体事实与引用保存在本轮完整结果中。"
                if len(answer) > 2000:
                    answer = f"资料理解结果：{result.status}。完整结果与原文引用已保存；历史不复制正文。"
            context.history = (*context.history,
                DocumentTurn(role="user", content=question, snapshot_id=request.snapshot_id, selected_documents=request.selected_documents),
                DocumentTurn(role="assistant", content=answer, snapshot_id=request.snapshot_id, selected_documents=request.selected_documents))[-self.settings.session_max_messages:]
            context.turn += 1
            context.last_result = result
            context.pending_issue_ids = tuple(i.issue_id for i in result.issues if i.blocks_answer)
            return DocumentChatResponse(session_id=session.id, turn=context.turn, result=result)

    def snapshot(self, session_id: UUID, snapshot_id: UUID) -> SnapshotView:
        session = self.store.read(session_id)
        if session.document_context is None:
            raise missing_snapshot()
        return session.document_context.view(snapshot_id, session.id)

"""Bounded session-owned document state; public schemas stay unchanged."""
from dataclasses import dataclass, field
from uuid import UUID
from pydantic import ValidationError
from app.core.errors import AppError
from app.core.document_processing import validate_result
from app.schemas.document import (Document, DocumentRef, DocumentSnapshot, DocumentTurn,
                                  SourceFailure, SnapshotView, UnderstandingResult)


def capacity_error():
    return AppError("DOCUMENT_CAPACITY", "资料容量已满，请减少资料或开始新会话。", 409)


def missing_snapshot():
    return AppError("DOCUMENT_SNAPSHOT_NOT_FOUND", "资料快照不存在或不属于此会话，请重新提供资料。", 404)


@dataclass
class DocumentContext:
    documents: dict[tuple[UUID, UUID], Document] = field(default_factory=dict)
    snapshots: dict[UUID, DocumentSnapshot] = field(default_factory=dict)
    active_snapshot_id: UUID | None = None
    selected_documents: tuple[DocumentRef, ...] = ()
    history: tuple[DocumentTurn, ...] = ()
    turn: int = 0
    pending_issue_ids: tuple[UUID, ...] = ()
    last_result: UnderstandingResult | None = None
    load_failures_by_snapshot: dict[UUID, tuple[SourceFailure, ...]] = field(default_factory=dict)

    def view(self, snapshot_id: UUID, session_id: UUID) -> SnapshotView:
        snapshot = self.snapshots.get(snapshot_id)
        if snapshot is None or snapshot.session_id != session_id:
            raise missing_snapshot()
        try:
            return SnapshotView(snapshot=snapshot,
                documents=tuple(self.documents[(r.document_id, r.version)] for r in snapshot.document_refs),
                failures=self.load_failures_by_snapshot[snapshot_id])
        except (KeyError, ValidationError):
            raise AppError("DOCUMENT_STATE_INVALID", "资料状态不一致，请重新载入。", 500) from None

    def select(self, snapshot_id: UUID, refs: tuple[DocumentRef, ...]):
        if self.active_snapshot_id != snapshot_id or self.selected_documents != refs:
            self.history = ()
            self.pending_issue_ids = ()
            self.last_result = None
        self.active_snapshot_id = snapshot_id
        self.selected_documents = refs

    def add(self, view: SnapshotView):
        sid = view.snapshot.snapshot_id
        if sid in self.snapshots:
            raise AppError("DOCUMENT_STATE_INVALID", "不能覆盖已经保存的资料快照。", 409)
        documents = dict(self.documents)
        for doc in view.documents:
            key = (doc.document_id, doc.version)
            if key in documents and documents[key] != doc:
                raise AppError("DOCUMENT_STATE_INVALID", "不能覆盖已经保存的资料版本。", 409)
            documents[key] = doc
        if len(documents) > 3 or len(self.snapshots) >= 2 or sum(len(d.raw_text) for d in documents.values()) > 36000:
            raise capacity_error()
        self.documents = documents
        self.snapshots[sid] = view.snapshot
        self.load_failures_by_snapshot[sid] = view.failures
        self.select(sid, view.snapshot.document_refs)

    def validate(self, session_id: UUID, history_limit: int, previous: "DocumentContext | None" = None):
        if len(self.documents) > 3 or len(self.snapshots) > 2 or sum(len(d.raw_text) for d in self.documents.values()) > 36000:
            raise capacity_error()
        if previous:
            # Existing document revisions, snapshots AND failed-source scope are append-only.
            for attribute in ("documents", "snapshots", "load_failures_by_snapshot"):
                old, new = getattr(previous, attribute), getattr(self, attribute)
                if any(key not in new or new[key] != value for key, value in old.items()):
                    raise AppError("DOCUMENT_STATE_INVALID", "不能改变已保存资料或失败来源的范围。", 409)
        if set(self.snapshots) != set(self.load_failures_by_snapshot):
            raise AppError("DOCUMENT_STATE_INVALID", "资料与失败来源记录不一致。", 500)
        if any(key != (doc.document_id, doc.version) for key, doc in self.documents.items()):
            raise AppError("DOCUMENT_STATE_INVALID", "资料版本索引不一致。", 500)
        for sid in self.snapshots:
            view = self.view(sid, session_id)
            if view.snapshot.snapshot_id != sid:
                raise AppError("DOCUMENT_STATE_INVALID", "资料快照索引不一致。", 500)
        if self.active_snapshot_id is not None:
            active = self.view(self.active_snapshot_id, session_id)
            if not self.selected_documents or not set(self.selected_documents) <= set(active.snapshot.document_refs):
                raise AppError("DOCUMENT_STATE_INVALID", "当前资料选择无效。", 500)
        elif self.snapshots or self.selected_documents or self.last_result:
            raise AppError("DOCUMENT_STATE_INVALID", "缺少当前资料快照。", 500)
        if len(self.history) > history_limit:
            raise AppError("DOCUMENT_STATE_INVALID", "资料对话超出长度限制。", 500)
        for turn in self.history:
            if turn.snapshot_id != self.active_snapshot_id or turn.selected_documents != self.selected_documents:
                raise AppError("DOCUMENT_STATE_INVALID", "资料历史混入其他快照。", 500)
        if self.last_result:
            validate_result(self.last_result, self.view(self.active_snapshot_id, session_id))
            if self.last_result.selected_documents != self.selected_documents:
                raise AppError("DOCUMENT_STATE_INVALID", "结果与当前资料选择不一致。", 500)
            if not set(self.pending_issue_ids) <= {i.issue_id for i in self.last_result.issues}:
                raise AppError("DOCUMENT_STATE_INVALID", "待补充信息引用无效。", 500)
        elif self.pending_issue_ids:
            raise AppError("DOCUMENT_STATE_INVALID", "缺少待补充信息对应结果。", 500)

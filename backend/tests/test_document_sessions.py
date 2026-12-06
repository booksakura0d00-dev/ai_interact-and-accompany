import asyncio
import copy
from uuid import uuid4
import pytest
from app.config import Settings
from app.core.errors import AppError
from app.core.sessions import SessionStore
from app.core.document_context import DocumentContext
from app.core.document_processing import make_snapshot
from app.schemas.chat import Message
from app.schemas.document import SourceFailure, FrozenErrorDetail
from document_fixtures import document


def populated(settings=None):
    store = SessionStore(settings or Settings())
    with store.transaction(None) as draft:
        draft.document_context = DocumentContext()
        bundle = make_snapshot((document(),), session_id=draft.id)
        draft.document_context.add(bundle)
        sid, snapshot_id = draft.id, bundle.snapshot.snapshot_id
    return store, sid, snapshot_id


def test_document_context_does_not_change_legacy_state():
    store, sid, snapshot_id = populated()
    with store.transaction(sid) as draft:
        draft.last_query = "旧聊天任务"
        draft.history.append(Message(role="user", content="原有聊天"))
    assert store.read(sid).document_context.active_snapshot_id == snapshot_id
    assert store.read(sid).last_query == "旧聊天任务"


def test_read_is_detached_and_does_not_renew_ttl():
    store, sid, _ = populated()
    touched = store.sessions[sid].touched
    detached = store.read(sid)
    detached.document_context.snapshots.clear()
    assert store.sessions[sid].document_context.snapshots
    assert store.sessions[sid].touched == touched


def test_expired_read_removes_document_and_does_not_restore():
    store, sid, _ = populated(Settings(session_ttl_seconds=1))
    store.sessions[sid].touched -= 2
    with pytest.raises(AppError) as error: store.read(sid)
    assert error.value.code == "SESSION_NOT_FOUND" and sid not in store.sessions


@pytest.mark.parametrize("new_session", [True, False])
def test_deepcopy_failure_cleans_up_and_unlocks(monkeypatch, new_session):
    store, sid, _ = populated()
    original = store.sessions[sid]
    def fail(_): raise RuntimeError("injected copy failure")
    monkeypatch.setattr(copy, "deepcopy", fail)
    with pytest.raises(RuntimeError):
        with store.transaction(None if new_session else sid): pass
    assert len(store.sessions) == 1 and store.sessions[sid] is original and not original.busy


@pytest.mark.parametrize("new_session", [True, False])
@pytest.mark.parametrize("after_write", [True, False])
def test_commit_failure_restores_old_entry(monkeypatch, new_session, after_write):
    store, sid, _ = populated()
    original = store.sessions[sid]
    touched = original.touched
    def fail(draft):
        if after_write: store.sessions[draft.id] = draft
        raise RuntimeError("injected commit failure")
    monkeypatch.setattr(store, "_commit", fail)
    with pytest.raises(RuntimeError):
        with store.transaction(None if new_session else sid) as draft:
            draft.last_query = "不应提交"
    assert len(store.sessions) == 1 and store.sessions[sid] is original
    assert original.last_query is None and original.touched == touched and not original.busy


def test_exception_and_cancellation_leave_no_half_state():
    store, sid, _ = populated()
    original = store.sessions[sid]
    async def cancel():
        with store.transaction(sid) as draft:
            draft.document_context.turn = 99
            raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError): asyncio.run(cancel())
    assert store.sessions[sid] is original and original.document_context.turn == 0 and not original.busy


@pytest.mark.parametrize("mutation", ["failure", "remove", "version", "snapshot"])
def test_prior_snapshot_and_failure_records_are_immutable_across_transactions(mutation):
    store, sid, snap = populated()
    original = store.sessions[sid]
    with pytest.raises(AppError):
        with store.transaction(sid) as draft:
            context = draft.document_context
            if mutation == "failure":
                context.load_failures_by_snapshot[snap] = (SourceFailure(source_id=None, title=None, url=None, is_mock=True,
                    error=FrozenErrorDetail(code="NEW", message="新失败")),)
            elif mutation == "remove": context.snapshots.clear()
            elif mutation == "version":
                key = next(iter(context.documents))
                context.documents[key] = context.documents[key].model_copy(update={"raw_text": "被覆盖原文"})
            else: context.snapshots[snap] = context.snapshots[snap].model_copy(update={"session_id": uuid4()})
    assert store.sessions[sid] is original and original.document_context.load_failures_by_snapshot[snap] == ()


def test_snapshot_capacity_and_document_capacity_rollback():
    store, sid, first = populated()
    with store.transaction(sid) as draft:
        draft.document_context.add(make_snapshot((document("第二份资料"),), session_id=sid))
    old = store.sessions[sid]
    with pytest.raises(AppError) as error:
        with store.transaction(sid) as draft:
            draft.document_context.add(make_snapshot((document("第三份资料"),), session_id=sid))
    assert error.value.code == "DOCUMENT_CAPACITY" and store.sessions[sid] is old
    another, other_id, _ = populated()
    with pytest.raises(AppError) as error:
        with another.transaction(other_id) as draft:
            draft.document_context.add(make_snapshot(tuple(document(f"第{i}份资料") for i in range(3)), session_id=other_id))
    assert error.value.code == "DOCUMENT_CAPACITY" and len(another.sessions[other_id].document_context.documents) == 1


def test_same_session_busy_and_different_sessions_progress():
    store, sid, _ = populated()
    with store.transaction(None) as draft: other = draft.id
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def first():
            with store.transaction(sid):
                entered.set()
                await release.wait()
        task = asyncio.create_task(first())
        await entered.wait()
        for operation in (lambda: store.read(sid),):
            with pytest.raises(AppError) as error: operation()
            assert error.value.code == "SESSION_BUSY"
        with pytest.raises(AppError):
            with store.transaction(sid): pass
        with store.transaction(other) as draft: draft.last_query = "不同会话可提交"
        release.set()
        await task
    asyncio.run(run())
    assert store.sessions[other].last_query == "不同会话可提交"


def test_global_capacity_with_documents_and_cleanup():
    store, sid, _ = populated(Settings(session_max_count=1, session_ttl_seconds=1))
    with pytest.raises(AppError) as error:
        with store.transaction(None): pass
    assert error.value.code == "SESSION_CAPACITY"
    store.sessions[sid].touched -= 2
    with store.transaction(None) as draft: new_id = draft.id
    assert sid not in store.sessions and new_id in store.sessions

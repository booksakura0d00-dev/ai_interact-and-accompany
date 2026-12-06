import asyncio
from datetime import datetime, timezone
from uuid import UUID, uuid4
import pytest
from fastapi.testclient import TestClient
from app.main import create_app
from app.config import Settings
from app.core.llm.mock import MockLLM
from app.core.errors import AppError
from app.schemas.document import (DocumentFetchResult, DocumentInput, SourceFailure, FrozenErrorDetail)
from document_fixtures import document

NOTICE = "【模拟资料】阅读活动定于2026年12月10日09:00在星灯社区二楼举行。\n到场请携带居民卡。活动免费。"
SECOND = "【模拟资料】体检活动定于2026年12月12日08:30在云铃服务中心一楼举行。\n到场请携带身份证和既往用药清单。"


class RecordingMock(MockLLM):
    def __init__(self): self.requests = []
    async def understand_document(self, request):
        self.requests.append(request)
        return await super().understand_document(request)


def load(client, text=NOTICE, session_id=None, completeness="full"):
    return client.post("/api/v1/documents", json={"mode": "provided_text", "session_id": session_id,
        "documents": [{"text": text, "title": "模拟通知", "completeness": completeness}]})


def ask(client, loaded, question=None, operation="ask", **overrides):
    payload = dict(session_id=loaded["session_id"], snapshot_id=loaded["snapshot_id"],
        selected_documents=[d["document_ref"] for d in loaded["documents"]], operation=operation, question=question)
    payload.update(overrides)
    return client.post("/api/v1/document-chat", json=payload)


def fetch_input(text=NOTICE, source_id="p3:notice"):
    d = document(text)
    source = d.source.model_copy(update={"source_id": source_id})
    return DocumentInput(source=source, title=d.title, title_is_generated=False, raw_text=text,
        paragraphs=None, retrieved_at=datetime.now(timezone.utc), completeness="full", revision_inputs=())


class SequenceSource:
    def __init__(self, *values): self.values, self.calls = list(values), 0
    async def fetch_documents(self, request):
        value = self.values[min(self.calls, len(self.values) - 1)]
        self.calls += 1
        if isinstance(value, Exception): raise value
        return value


def test_load_summary_three_questions_fixed_snapshot_and_exact_history():
    llm = RecordingMock()
    with TestClient(create_app(Settings(), document_llm=llm)) as client:
        loaded = load(client).json()
        assert loaded["status"] == "loaded"
        responses = [ask(client, loaded, operation="summarize")]
        responses += [ask(client, loaded, q) for q in ("几点开始？", "在什么地方？", "需要带什么？")]
        assert all(r.status_code == 200 for r in responses)
        assert [r.json()["turn"] for r in responses] == [1, 2, 3, 4]
        for response in responses:
            assert response.json()["result"]["snapshot_id"] == loaded["snapshot_id"]
        assert [len(r.history) for r in llm.requests] == [0, 2, 4, 6]
        assert all(r.documents[0].raw_text == NOTICE for r in llm.requests)
        assert any(f["value"] == "09:00" for f in responses[1].json()["result"]["important_facts"])
        assert any("居民卡" in f["value"] for f in responses[-1].json()["result"]["important_facts"] if f["value"])
        context = client.app.state.documents.store.read(UUID(loaded["session_id"])).document_context
        assert len(context.documents) == 1 and len(context.history) == 8
        assert all(not hasattr(t, "raw_text") for t in context.history)


def test_switch_document_and_back_resets_history_and_keeps_old_original():
    llm = RecordingMock()
    with TestClient(create_app(Settings(), document_llm=llm)) as client:
        first = load(client).json()
        assert ask(client, first, "几点？").status_code == 200
        second = load(client, SECOND, first["session_id"]).json()
        response = ask(client, second, "几点，需要带什么？").json()
        assert llm.requests[-1].history == ()
        assert llm.requests[-1].documents[0].raw_text == SECOND
        assert response["result"]["selected_documents"] == [d["document_ref"] for d in second["documents"]]
        assert not any(f["value"] == "09:00" for f in response["result"]["important_facts"])
        old = client.get(f"/api/v1/document-snapshots/{first['snapshot_id']}", params={"session_id": first["session_id"]})
        assert old.json()["documents"][0]["raw_text"] == NOTICE
        assert ask(client, first, "几点？").status_code == 200
        assert llm.requests[-1].history == () and llm.requests[-1].documents[0].raw_text == NOTICE


def test_two_sessions_cannot_read_or_select_each_others_snapshot():
    with TestClient(create_app(Settings())) as client:
        a, b = load(client).json(), load(client, SECOND).json()
        assert client.get(f"/api/v1/document-snapshots/{a['snapshot_id']}", params={"session_id": b["session_id"]}).status_code == 404
        assert ask(client, a, "几点？", session_id=b["session_id"]).status_code == 404
        assert ask(client, a, "几点？", selected_documents=[b["documents"][0]["document_ref"]]).status_code == 422


def test_evidence_positions_resolve_through_snapshot_view_without_query_extension():
    with TestClient(create_app(Settings())) as client:
        loaded = load(client).json()
        result = ask(client, loaded, "几点，在哪里？").json()["result"]
        response = client.get(f"/api/v1/document-snapshots/{loaded['snapshot_id']}", params={"session_id": loaded["session_id"]})
        assert response.status_code == 200
        docs = {(d["document_id"], d["version"]): d for d in response.json()["documents"]}
        evidence = {e["evidence_id"]: e for e in result["evidence"]}
        for fact in result["important_facts"]:
            for eid in fact["evidence_ids"]:
                e = evidence[eid]; ref = e["document_ref"]
                doc = docs[(ref["document_id"], ref["version"])]
                assert doc["raw_text"][e["start_char"]:e["end_char"]] == e["quote"]
        for key in ("fact_id", "evidence_id"):
            assert client.get(f"/api/v1/document-snapshots/{loaded['snapshot_id']}",
                params={"session_id": loaded["session_id"], key: str(uuid4())}).status_code == 422


def test_ttl_expiry_read_does_not_extend_and_old_docs_unavailable():
    from uuid import UUID
    with TestClient(create_app(Settings(session_ttl_seconds=1))) as client:
        loaded = load(client).json()
        store = client.app.state.dialogue.store
        sid = UUID(loaded["session_id"])
        touched = store.sessions[sid].touched
        assert client.get(f"/api/v1/document-snapshots/{loaded['snapshot_id']}", params={"session_id": str(sid)}).status_code == 200
        assert store.sessions[sid].touched == touched
        store.sessions[sid].touched -= 2
        assert ask(client, loaded, "几点？").json()["error"]["code"] == "SESSION_NOT_FOUND"
        assert client.get(f"/api/v1/document-snapshots/{loaded['snapshot_id']}", params={"session_id": str(sid)}).status_code == 404


def test_partial_failure_persists_across_questions_and_refresh_never_edits_old_record():
    failure = SourceFailure(source_id="p3:unread", title="未读取", url=None, is_mock=True,
        error=FrozenErrorDetail(code="UNAVAILABLE", message="模拟不可用"))
    source = SequenceSource(DocumentFetchResult(status="partial", documents=(fetch_input(),), failures=(failure,), message=None),
        DocumentFetchResult(status="ok", documents=(fetch_input(),), failures=(), message=None))
    with TestClient(create_app(Settings(), document_source=source)) as client:
        first = client.post("/api/v1/documents", json={"mode": "search", "query": "社区"}).json()
        for q in ("几点？", "在哪里？", "带什么？"):
            response = ask(client, first, q)
            assert response.status_code == 200
            assert any(i["kind"] == "source_warning" for i in response.json()["result"]["issues"])
        assert source.calls == 1
        second = client.post("/api/v1/documents", json={"mode": "search", "query": "社区", "session_id": first["session_id"]}).json()
        assert second["snapshot_id"] != first["snapshot_id"] and second["failures"] == []
        old = client.get(f"/api/v1/document-snapshots/{first['snapshot_id']}", params={"session_id": first["session_id"]}).json()
        assert old["failures"][0]["source_id"] == "p3:unread"
        assert old["documents"][0]["document_id"] == second["documents"][0]["document_ref"]["document_id"]
        assert old["documents"][0]["version"] != second["documents"][0]["document_ref"]["version"]


@pytest.mark.parametrize("status", ["no_results", "unavailable"])
def test_domain_source_failures_do_not_create_empty_snapshot_or_replace_active(status):
    from uuid import UUID
    failures = () if status == "no_results" else (SourceFailure(source_id=None, title=None, url=None, is_mock=True,
        error=FrozenErrorDetail(code="UNAVAILABLE", message="模拟失败")),)
    source = SequenceSource(DocumentFetchResult(status=status, documents=(), failures=failures, message=None))
    with TestClient(create_app(Settings(), document_source=source)) as client:
        first = load(client).json()
        result = client.post("/api/v1/documents", json={"mode": "search", "query": "社区", "session_id": first["session_id"]})
        assert result.status_code == 200 and result.json()["snapshot_id"] is None
        assert client.app.state.documents.store.sessions[UUID(first["session_id"])].document_context.active_snapshot_id == UUID(first["snapshot_id"])


@pytest.mark.parametrize("code,status", [("LLM_TIMEOUT", 504), ("LLM_INVALID_RESPONSE", 502), ("DOCUMENT_EVIDENCE_INVALID", 502)])
def test_model_failures_roll_back_document_history_and_selection(code, status):
    from uuid import UUID
    class Broken(RecordingMock):
        fail = False
        async def understand_document(self, request):
            if self.fail: raise AppError(code, "模拟模型失败", status, True)
            return await super().understand_document(request)
    llm = Broken()
    with TestClient(create_app(Settings(), document_llm=llm)) as client:
        first = load(client).json(); ask(client, first, "几点？")
        second = load(client, SECOND, first["session_id"]).json(); ask(client, second, "几点？")
        store = client.app.state.documents.store; sid = UUID(first["session_id"])
        old = store.sessions[sid]; touched = old.touched
        llm.fail = True
        response = ask(client, first, "几点？")
        assert response.status_code == status and store.sessions[sid] is old
        assert old.touched == touched and not old.busy


def test_transport_timeout_is_bounded_and_rolls_back():
    from uuid import UUID
    class Slow(MockLLM):
        async def understand_document(self, request): await asyncio.sleep(1)
    with TestClient(create_app(Settings(llm_timeout_seconds=.001), document_llm=Slow())) as client:
        first = load(client).json()
        response = ask(client, first, "几点？")
        assert response.status_code == 504
        context = client.app.state.documents.store.read(UUID(first["session_id"])).document_context
        assert context.turn == 0 and not context.history


def test_commit_error_returns_error_and_not_success_or_partial_session(monkeypatch):
    with TestClient(create_app(Settings())) as client:
        store = client.app.state.documents.store
        def fail(draft):
            store.sessions[draft.id] = draft
            raise RuntimeError("sensitive uncommitted document")
        monkeypatch.setattr(store, "_commit", fail)
        response = load(client)
        assert response.status_code == 500 and "sensitive" not in response.text
        assert store.sessions == {}


def test_query_source_timeout_and_invalid_output_roll_back():
    class SlowSource:
        async def fetch_documents(self, request): await asyncio.sleep(1)
    for source, code in [(SlowSource(), "KNOWLEDGE_TIMEOUT"), (SequenceSource({"status": "ok", "documents": []}), "DOCUMENT_SOURCE_INVALID")]:
        with TestClient(create_app(Settings(integration_timeout_seconds=.001), document_source=source)) as client:
            response = client.post("/api/v1/documents", json={"mode": "search", "query": "社区"})
            assert response.json()["error"]["code"] == code and not client.app.state.documents.store.sessions


def test_real_provider_gate_is_never_bypassed_by_api_or_mock_metadata():
    class External:
        is_mock = False
        async def understand_document(self, request): pytest.fail("External provider must not be called")
    with TestClient(create_app(Settings(), document_llm=External())) as client:
        for first in (load(client).json(), client.post("/api/v1/documents", json={"mode": "search", "query": "社区"}).json()):
            response = ask(client, first, "几点？")
            assert response.status_code == 422 and response.json()["error"]["code"] == "DOCUMENT_REAL_DATA_DISABLED"


def test_document_default_mock_independent_of_legacy_provider_config():
    settings = Settings(llm_mode="openai_compatible", llm_model="deepseek-flash", llm_api_key="synthetic-test-only")
    with TestClient(create_app(settings)) as client:
        first = load(client).json()
        out = ask(client, first, "几点？")
        assert out.status_code == 200 and out.json()["result"]["provenance"]["llm_mode"] == "mock"


def test_old_confirmation_history_survives_document_work():
    from uuid import UUID
    with TestClient(create_app(Settings())) as client:
        old = client.post("/api/v1/chat", json={"text": "那个"}).json()
        store = client.app.state.dialogue.store; sid = UUID(old["session_id"])
        before = store.read(sid)
        loaded = load(client, session_id=old["session_id"]).json()
        assert ask(client, loaded, "几点？").status_code == 200
        after = store.read(sid)
        for field in ("history", "pending", "confirmation_id", "last_query", "turn", "awaiting_details", "replacements"):
            assert getattr(before, field) == getattr(after, field)
        confirmed = client.post("/api/v1/confirm", json={"session_id": old["session_id"],
            "confirmation_id": old["confirmation_id"], "confirmed": False})
        assert confirmed.status_code == 200


def test_capacity_and_history_bound_and_missing_complete_flag():
    from uuid import UUID
    with TestClient(create_app(Settings(session_max_messages=4))) as client:
        first = load(client, completeness="unknown").json()
        for q in ("几点？", "在哪里？", "怎么报名？"):
            assert ask(client, first, q).status_code == 200
        context = client.app.state.documents.store.read(UUID(first["session_id"])).document_context
        assert len(context.history) == 4
        assert not any(f.state == "missing" for f in context.last_result.important_facts)
        second = load(client, SECOND, first["session_id"])
        assert second.status_code == 200
        assert load(client, "第三份", first["session_id"]).json()["error"]["code"] == "DOCUMENT_CAPACITY"


@pytest.mark.parametrize("patch", [{"session_id": "invalid"}, {"documents": [{"text": "字" * 12001}]},
    {"documents": [{"text": "通知", "completeness": None}]}, {"documents": [{"text": "通知", "is_mock": True}]},
    {"mode": "document_input", "source": {}}, {"synthetic_input": True}])
def test_invalid_or_privilege_claiming_load_requests(patch):
    with TestClient(create_app(Settings())) as client:
        payload = {"mode": "provided_text", "documents": [{"text": "模拟通知"}]}
        payload.update(patch)
        assert client.post("/api/v1/documents", json=payload).status_code == 422


def test_openapi_preserves_only_confirmed_routes_and_shapes():
    with TestClient(create_app(Settings())) as client:
        schema = client.get("/openapi.json").json()
        paths = schema["paths"]
        assert all(p in paths for p in ("/api/v1/chat", "/api/v1/confirm", "/api/v1/documents", "/api/v1/document-chat", "/api/v1/document-snapshots/{snapshot_id}"))
        params = paths["/api/v1/document-snapshots/{snapshot_id}"]["get"]["parameters"]
        assert {p["name"] for p in params} == {"snapshot_id", "session_id"}


@pytest.mark.parametrize("corruption,code", [("structure", "LLM_INVALID_RESPONSE"), ("quote", "DOCUMENT_EVIDENCE_INVALID")])
def test_actual_invalid_model_output_rolls_back_through_understanding_service(corruption, code):
    class Corruptible(MockLLM):
        fail = False
        async def understand_document(self, request):
            result = await super().understand_document(request)
            if not self.fail:
                return result
            if corruption == "structure":
                return {"subjects": [], "invented_field": "must be rejected"}
            payload = result.model_dump(mode="json")
            fact = next(f for f in payload["facts"] if f["citations"])
            fact["citations"][0]["quote"] = "这段引文根本不在通知中"
            return payload
    llm = Corruptible()
    with TestClient(create_app(Settings(), document_llm=llm)) as client:
        loaded = load(client).json()
        assert ask(client, loaded, "几点？").status_code == 200
        store = client.app.state.documents.store
        sid = UUID(loaded["session_id"])
        original = store.sessions[sid]
        llm.fail = True
        response = ask(client, loaded, "在哪里？")
        assert response.status_code == 502 and response.json()["error"]["code"] == code
        assert store.sessions[sid] is original and not original.busy
        assert original.document_context.turn == 1 and len(original.document_context.history) == 2


def test_unknown_session_and_missing_snapshot_are_distinct_without_creating_state():
    with TestClient(create_app(Settings())) as client:
        response = load(client, session_id=str(uuid4()))
        assert response.status_code == 404 and response.json()["error"]["code"] == "SESSION_NOT_FOUND"
        assert not client.app.state.documents.store.sessions
        loaded = load(client).json()
        response = ask(client, loaded, "几点？", snapshot_id=str(uuid4()))
        assert response.status_code == 404 and response.json()["error"]["code"] == "DOCUMENT_SNAPSHOT_NOT_FOUND"
        context = client.app.state.documents.store.read(UUID(loaded["session_id"])).document_context
        assert context.turn == 0 and not context.history


def test_selection_change_within_one_snapshot_resets_history_and_uses_selected_original():
    llm = RecordingMock()
    with TestClient(create_app(Settings(), document_llm=llm)) as client:
        loaded = client.post("/api/v1/documents", json={"mode": "provided_text", "documents": [
            {"text": NOTICE, "title": "模拟阅读通知", "completeness": "full"},
            {"text": SECOND, "title": "模拟体检通知", "completeness": "full"}]}).json()
        refs = [d["document_ref"] for d in loaded["documents"]]
        assert ask(client, loaded, "几点？", selected_documents=[refs[0]]).status_code == 200
        assert ask(client, loaded, "在哪里？", selected_documents=[refs[0]]).status_code == 200
        assert len(llm.requests[-1].history) == 2
        assert ask(client, loaded, "带什么？", selected_documents=[refs[1]]).status_code == 200
        assert llm.requests[-1].history == ()
        assert len(llm.requests[-1].documents) == 1 and llm.requests[-1].documents[0].raw_text == SECOND


def test_provided_text_paragraph_limit_is_client_error_and_leaves_no_session():
    with TestClient(create_app(Settings())) as client:
        response = load(client, "\n".join(f"模拟段落{i}" for i in range(101)))
        assert response.status_code == 422 and response.json()["error"]["code"] == "DOCUMENT_INPUT_INVALID"
        assert not client.app.state.documents.store.sessions

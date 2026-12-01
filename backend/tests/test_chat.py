import asyncio
from uuid import uuid4
import pytest
from fastapi.testclient import TestClient
from app.config import Settings
from app.core.errors import AppError
from app.core.llm.mock import MockLLM
from app.main import create_app
from app.schemas.intent import IntentCategory, IntentResult


def send(client, text, session_id=None):
    response = client.post("/api/v1/chat", json={"text": text, "session_id": session_id})
    assert response.status_code == 200, response.text
    return response.json()


def confirm(client, prior, confirmed=True, corrected_text=None):
    return client.post("/api/v1/confirm", json={"session_id": prior["session_id"], "confirmation_id": prior["confirmation_id"], "confirmed": confirmed, "corrected_text": corrected_text})


def test_health_and_openapi(client):
    assert client.get("/health").json()["llm_mode"] == "mock"
    paths = client.get("/openapi.json").json()["paths"]
    assert {"/api/v1/chat", "/api/v1/confirm", "/health"} <= paths.keys()


@pytest.mark.parametrize("text,category", [("手机字体怎么调大", "knowledge"), ("查询社区活动通知", "information"), ("帮我预约图书馆", "service"), ("那个……", "unclear"), ("降压药能不能多吃一片", "high_risk")])
def test_intent_categories(client, text, category):
    result = send(client, text)
    assert result["intent"]["category"] == category


def test_end_to_end_context_confirmation_and_correction(client):
    first = send(client, "查询社区活动通知")
    assert first["sources"][0]["is_mock"] and first["sources"][0]["url"] is None
    pending = send(client, "昨天说的那个东西", first["session_id"])
    assert pending["status"] == "needs_clarification" and pending["can_confirm"]
    assert "社区" in pending["message"]
    answer = confirm(client, pending).json()
    assert answer["status"] == "answered" and answer["sources"]
    pending2 = send(client, "那个", answer["session_id"])
    corrected = confirm(client, pending2, False, "手机字体怎么调大").json()
    assert corrected["status"] == "answered"
    assert "手机" in corrected["intent"]["query"]
    assert corrected["turn"] == 5
    assert "Mock" in corrected["message"]


def test_no_history_does_not_invent_topic(client):
    pending = send(client, "帮我看看那个……昨天说的那个东西。")
    assert "社区" not in pending["message"] and pending["can_confirm"] is False
    result = confirm(client, pending).json()
    assert result["status"] == "needs_clarification" and not result["sources"]


def test_denial_and_vague_correction_forget_rejected_candidate(client):
    first = send(client, "社区活动通知")
    pending = send(client, "那个", first["session_id"])
    correction = confirm(client, pending, False, "不是那个").json()
    assert not correction["can_confirm"] and "社区" not in correction["message"]
    result = send(client, "是的", first["session_id"])
    assert result["status"] == "needs_clarification"


def test_plain_yes_and_no(client):
    first = send(client, "社区活动通知")
    send(client, "那个", first["session_id"])
    assert send(client, "是的", first["session_id"])["status"] == "answered"
    send(client, "那个", first["session_id"])
    assert not send(client, "不是", first["session_id"])["can_confirm"]


def test_stale_and_duplicate_confirmation(client):
    first = send(client, "社区活动通知")
    pending = send(client, "那个", first["session_id"])
    newer = send(client, "那个", first["session_id"])
    assert confirm(client, pending).json()["error"]["code"] == "STALE_CONFIRMATION"
    assert confirm(client, newer).status_code == 200
    assert confirm(client, newer).json()["error"]["code"] == "NO_PENDING_CONFIRMATION"


def test_sessions_are_isolated(client):
    send(client, "社区活动通知")
    assert not send(client, "那个")["can_confirm"]
    response = client.post("/api/v1/chat", json={"text": "手机字体", "session_id": str(uuid4())})
    assert response.status_code == 404


@pytest.mark.parametrize("payload", [{"text": " "}, {"text": "x" * 2001}, {"text": 123}, {"text": "手机字体", "session_id": "bad"}, {"text": "手机字体", "unknown": True}, {}])
def test_input_validation(client, payload):
    response = client.post("/api/v1/chat", json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_confirm_validation(client):
    pending = send(client, "那个")
    assert confirm(client, pending, True, "手机字体").status_code == 422
    assert confirm(client, pending, "false").status_code == 422


def test_no_results_and_operation_not_executed(client):
    result = send(client, "火星的天气情况")
    assert not result["sources"] and "没有" in result["message"]
    assert "不能代您" in send(client, "帮我预约图书馆")["message"]


def test_risky_correction_bypasses_llm_and_knowledge(client):
    pending = send(client, "那个")
    result = confirm(client, pending, False, "帮我转账给别人").json()
    assert result["intent"]["category"] == "high_risk" and not result["sources"]
    assert result["confirmation_id"] is None


class FailingKnowledge:
    async def search(self, request):
        raise AppError("KNOWLEDGE_UNAVAILABLE", "资料服务不可用。", 503, True)


def test_upstream_error_rolls_back_pending(client):
    first = send(client, "社区活动通知")
    pending = send(client, "那个", first["session_id"])
    service = client.app.state.dialogue
    original = service.knowledge
    service.knowledge = FailingKnowledge()
    failed = confirm(client, pending)
    assert failed.status_code == 503
    service.knowledge = original
    assert confirm(client, pending).json()["status"] == "answered"


def test_knowledge_timeout():
    class SlowKnowledge:
        async def search(self, request):
            await asyncio.sleep(.1)
    with TestClient(create_app(Settings(integration_timeout_seconds=.01), knowledge=SlowKnowledge())) as client:
        response = client.post("/api/v1/chat", json={"text": "手机字体"})
        assert response.status_code == 504
        assert response.json()["error"]["code"] == "KNOWLEDGE_TIMEOUT"


def test_low_confidence_always_clarifies():
    class LowConfidence(MockLLM):
        async def analyze(self, text, history, last_query):
            return IntentResult(category=IntentCategory.knowledge, summary="手机字体", query="手机字体", confidence=.2)
    with TestClient(create_app(Settings(), llm=LowConfidence())) as client:
        result = send(client, "帮我调字")
        assert result["status"] == "needs_clarification" and result["can_confirm"]
        followup = confirm(client, result).json()
        assert followup["status"] == "needs_clarification"
        assert not followup["can_confirm"]


def test_high_risk_never_calls_model_or_search():
    class NeverLLM(MockLLM):
        async def analyze(self, *args):
            raise AssertionError("Safety must run first")
    with TestClient(create_app(Settings(), llm=NeverLLM(), knowledge=FailingKnowledge())) as client:
        assert send(client, "血压高能加药吗")["intent"]["category"] == "high_risk"


def test_unexpected_error_redacts_payload():
    class BrokenKnowledge:
        async def search(self, request):
            raise RuntimeError("sensitive-test-value")
    with TestClient(create_app(Settings(), knowledge=BrokenKnowledge()), raise_server_exceptions=False) as client:
        response = client.post("/api/v1/chat", json={"text": "手机字体"}, headers={"Origin": "http://localhost:5173"})
        assert response.status_code == 500 and "sensitive-test-value" not in response.text
        assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
        assert client.get("/missing").json()["status"] == "error"


def test_maximum_length_query_can_be_clarified(client):
    first = send(client, "查询" + "某" * 1998)
    pending = send(client, "那个", first["session_id"])
    assert pending["status"] == "needs_clarification"
    assert len(pending["intent"]["query"]) == 2000
    assert len(pending["message"]) < 300

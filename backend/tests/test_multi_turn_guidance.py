"""Context and accessibility guidance through the normal chat entry point."""
import json
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.core.dialogue_guidance import guidance_request
from app.core.errors import AppError
from app.core.llm.provider import OpenAICompatibleLLM
from app.main import create_app
from app.schemas.knowledge import KnowledgeResult, Source

FIRST = "我用的是华为手机，你能不能一步一步教我调大字体？"
SIMPLER = "我年纪大了，不太会找设置，你能说得再简单一点吗？"
BLOCKED = "如果我找不到这个功能怎么办？"
FONT_QUERY = "华为手机怎么调大字体"
VOLUME_QUERY = "手机怎么调大音量"
OTHER = "换个问题，我想调大音量"
URL = "https://example.org/huawei-font?source=test"


def knowledge_intent(query):
    return {"category": "knowledge", "summary": query, "query": query, "confidence": .98}


def clarify():
    return {"category": "unclear", "summary": "需要澄清", "query": None, "confidence": .2,
            "clarification_question": "您想设置哪个功能？"}


def completion(content, *, data=True):
    message = json.dumps(content, ensure_ascii=False) if data else content
    return httpx.Response(200, json={"choices": [{"message": {"content": message}, "finish_reason": "stop"}]})


class KnowledgeFixture:
    def __init__(self, result=None):
        self.requests = []
        self.result = result if result is not None else KnowledgeResult(message="没有找到可靠资料。")
        self.raise_for_volume = False

    async def search(self, request):
        self.requests.append(request.query)
        if self.raise_for_volume and "音量" in request.query:
            raise AppError("KNOWLEDGE_TIMEOUT", "测试用超时", 504)
        return self.result


class ChatFixture:
    def __init__(self, knowledge=None, answer="请按资料里的两步调整字号，先打开设置，再查看字体大小。", **changes):
        self.intents = []
        self.answers = []
        self.knowledge = knowledge if knowledge is not None else KnowledgeFixture()
        cfg = Settings(llm_mode="openai_compatible", llm_model="offline-fixture",
                       llm_api_key=uuid4().hex, llm_json_mode=True, **changes)

        def upstream(request):
            payload = json.loads(json.loads(request.content)["messages"][-1]["content"])
            if "history" not in payload:
                self.answers.append(payload)
                return completion(answer, data=False)
            self.intents.append(payload)
            text = payload["text"]
            if text in {FIRST, FONT_QUERY}:
                return completion(knowledge_intent(FONT_QUERY))
            if "音量" in text:
                return completion(knowledge_intent(VOLUME_QUERY))
            if text == "那个":
                pending = clarify()
                pending["query"] = payload["last_query"]
                return completion(pending)
            return completion(clarify())

        model = OpenAICompatibleLLM(cfg, httpx.MockTransport(upstream))
        self.app = create_app(cfg, llm=model, knowledge=self.knowledge)

    def session(self, session_id):
        return self.app.state.dialogue.store.read(UUID(session_id))


def send(client, text, session=None):
    response = client.post("/api/v1/chat", json={"text": text, "session_id": session})
    assert response.status_code == 200, response.text
    return response.json()


def test_three_rounds_keep_huawei_font_context_with_insufficient_evidence():
    fixture = ChatFixture()
    with TestClient(fixture.app) as client:
        first = send(client, FIRST)
        sid = first["session_id"]
        second = send(client, SIMPLER, sid)
        third = send(client, BLOCKED, sid)
        session = fixture.session(sid)
    assert ("华为手机" in first["message"] and "没有找到" in first["message"]
            and "您现在在手机桌面吗" in first["message"])
    assert "华为手机" in second["message"] and "能看到" in second["message"]
    assert "华为手机" in third["message"] and "屏幕上认得的一个词" in third["message"]
    assert all(row["session_id"] == sid and row["status"] == "answered"
               and row["intent"]["query"] == FONT_QUERY and not row["can_confirm"]
               for row in (first, second, third))
    assert [row["turn"] for row in (first, second, third)] == [1, 2, 3]
    assert [message.content for message in session.history if message.role == "user"] == [FIRST, SIMPLER, BLOCKED]
    assert len(session.history) == 6 and session.last_query == FONT_QUERY
    assert len(fixture.intents) == 1 and fixture.knowledge.requests == [FONT_QUERY] and not fixture.answers
    assert all(not row["sources"] for row in (first, second, third))


def test_simplifying_supported_answer_gives_one_short_step_with_original_source():
    evidence = KnowledgeResult(
        provider_kind="zhihu", results=[
            Source(title="华为手机字体设置", snippet="打开设置，点字体大小。选择合适的字号。",
                   source_name="测试资料", url=URL),
        ],
    )
    fixture = ChatFixture(KnowledgeFixture(evidence), answer="按操作顺序阅读这份资料。打开设置，点字体大小，然后选择合适的字号。")
    with TestClient(fixture.app) as client:
        first = send(client, FIRST)
        second = send(client, "再简单一点", first["session_id"])
    assert "先做一步：打开设置，点字体大小。（来源 1）" in second["message"]
    assert "选择合适的字号" not in second["message"]
    assert [row["url"] for row in second["sources"]] == [URL]
    assert "沿用此前的来源。" in second["warnings"] and not second["is_mock"]
    assert len(fixture.answers) == len(fixture.intents) == len(fixture.knowledge.requests) == 1


def test_getting_stuck_changes_instruction_instead_of_repeating_previous_step():
    evidence = KnowledgeResult(results=[
        Source(title="华为手机字体设置", snippet="打开设置，点字体大小。", source_name="测试资料", url=URL),
    ])
    fixture = ChatFixture(KnowledgeFixture(evidence))
    with TestClient(fixture.app) as client:
        first = send(client, FIRST)
        stuck = send(client, "找不到这个功能", first["session_id"])
    assert "找不到也没关系" in stuck["message"] and "屏幕上认得的一个词" in stuck["message"]
    assert "点字体大小" not in stuck["message"] and "您想设置哪个功能" not in stuck["message"]
    assert stuck["intent"]["query"] == FONT_QUERY and len(fixture.intents) == 1


@pytest.mark.parametrize("change", [OTHER, "再简单一点，但我现在想调大音量"])
def test_new_volume_task_replaces_font_task_even_with_a_guidance_phrase(change):
    fixture = ChatFixture()
    with TestClient(fixture.app) as client:
        sid = send(client, FIRST)["session_id"]
        send(client, SIMPLER, sid)
        new_topic = send(client, change, sid)
        follow_up = send(client, BLOCKED, sid)
        stored = fixture.session(sid)
    assert new_topic["intent"]["query"] == follow_up["intent"]["query"] == stored.last_query == VOLUME_QUERY
    assert "音量" in follow_up["message"] and "字体" not in follow_up["message"] and "华为" not in follow_up["message"]
    assert fixture.knowledge.requests == [FONT_QUERY, VOLUME_QUERY] and len(fixture.intents) == 2


def test_session_isolation_history_boundary_and_existing_confirmation():
    fixture = ChatFixture(session_max_messages=4)
    with TestClient(fixture.app) as client:
        sid = send(client, FIRST)["session_id"]
        for _ in range(3):
            send(client, SIMPLER, sid)
        clarification = send(client, "那个", sid)
        assert clarification["status"] == "needs_clarification" and clarification["can_confirm"]
        intent_input = fixture.intents[-1]
        assert intent_input["last_query"] == FONT_QUERY and len(intent_input["history"]) == 4
        assert all("养老金" not in message["content"] for message in intent_input["history"])
        other = send(client, BLOCKED)
        assert other["session_id"] != sid and other["status"] == "needs_clarification"
        assert fixture.intents[-1]["last_query"] is None and not fixture.intents[-1]["history"]
        confirmed = client.post("/api/v1/confirm", json={
            "session_id":sid, "confirmation_id":clarification["confirmation_id"], "confirmed":True,
        })
        assert confirmed.status_code == 200 and confirmed.json()["status"] == "answered"


@pytest.mark.parametrize("result", [KnowledgeResult(), KnowledgeResult(results=[
    Source(title="iPhone 字体教程", snippet="打开显示与亮度，点字体大小。", source_name="另一款设备", url=URL),
])])
def test_missing_or_wrong_device_evidence_does_not_generate_a_menu(result):
    fixture = ChatFixture(KnowledgeFixture(result), answer="这是不应运行的华为菜单。")
    with TestClient(fixture.app) as client:
        first = send(client, FIRST)
        second = send(client, SIMPLER, first["session_id"])
    assert not fixture.answers
    assert not first["sources"] and not second["sources"]
    assert all("显示与亮度" not in row["message"] and "不应运行" not in row["message"] for row in (first, second))
    assert "华为手机" in second["message"] and "设置" in second["message"]


def test_failed_topic_change_rolls_back_and_previous_guidance_still_works():
    fixture = ChatFixture()
    with TestClient(fixture.app) as client:
        sid = send(client, FIRST)["session_id"]
        fixture.knowledge.raise_for_volume = True
        error = client.post("/api/v1/chat", json={"text": OTHER,"session_id":sid})
        assert error.status_code == 504
        stored = fixture.session(sid)
        assert stored.turn == 1 and stored.last_query == FONT_QUERY and len(stored.history) == 2
        retry = send(client, BLOCKED, sid)
    assert retry["turn"] == 2 and "华为手机" in retry["message"]


def test_explicit_scope_and_multi_topic_reference_remain_conservative():
    assert guidance_request("再简单一点，另外我想知道养老认证怎么做") is None
    assert guidance_request("怎么开始设置手机音量") is None
    assert guidance_request("这个选项在哪") is None
    assert guidance_request("这个功能怎么办") == "blocked"
    assert guidance_request("我还是找不到这个功能") == "blocked"

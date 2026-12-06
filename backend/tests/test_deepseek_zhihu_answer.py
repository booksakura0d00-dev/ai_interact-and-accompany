"""Exercise the saved-source answer path without real external calls."""
import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from app.config import Settings
from app.core.llm.mock import MockLLM
from app.core.llm.provider import OpenAICompatibleLLM
from app.integrations.knowledge import build_knowledge_service
from app.integrations.knowledge.config import Settings as KnowledgeSettings
from app.integrations.knowledge.providers.zhihu_search import ZhihuSearchProvider
from app.integrations.knowledge.service import KnowledgeService
from app.main import create_app
from app.schemas.knowledge import KnowledgeResult, Source, SourceExcerpt

ARCHIVE = json.loads((Path(__file__).parent / "fixtures" / "zhihu_saved_font_source.json").read_text(encoding="utf8"))
QUESTION = "老年人使用智能手机时，如何开启字体放大和屏幕朗读功能？"
BASE_INTENT = {"category": "knowledge", "summary": "查看手机无障碍功能", "query": QUESTION, "confidence": .98}


def mocked_chat_completion(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})


def source_item(*, snippet=None):
    return {
        "Title": ARCHIVE["title"], "ContentText": snippet or "".join(ARCHIVE["steps"]), "Url": ARCHIVE["url"],
        "AuthorName": ARCHIVE["source_name"].partition(" · ")[2], "ContentID": "offline-archive",
    }


class SavedKnowledge:
    def __init__(self, *, result=None):
        steps = ARCHIVE["steps"]
        source = Source(title=ARCHIVE["title"], source_name=ARCHIVE["source_name"],
                        url=ARCHIVE["url"], snippet="".join(steps))
        self.result = result if result is not None else KnowledgeResult(
            results=[source], provider_kind="zhihu",
            message="检索仅覆盖字体放大；未找到屏幕朗读的可靠资料。来源 1 对应字体放大。",
            missing_topics=["屏幕朗读"],
            partial_excerpts=[SourceExcerpt(source_index=1, text=s) for s in steps],
        )

    async def search(self, query):
        return self.result


def settings(**overrides):
    return Settings(llm_mode="openai_compatible", llm_api_key=uuid4().hex, llm_model="offline-model",
                    llm_json_mode=True, **overrides)


def configure_app(handler, *, knowledge=None, config=None):
    cfg = config if config is not None else settings()
    requests = []

    async def completion(request):
        body = json.loads(request.content)
        payload = json.loads(body["messages"][-1]["content"])
        requests.append((body, payload))
        if "history" in payload:
            return mocked_chat_completion(json.dumps(BASE_INTENT, ensure_ascii=False))
        return await handler(request, body, payload)

    model = OpenAICompatibleLLM(cfg, httpx.MockTransport(completion))
    return create_app(cfg, llm=model, knowledge=knowledge or SavedKnowledge()), requests


async def run_chat(app, *, follow_up=False):
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client:
            first = await client.post("/api/v1/chat", json={"text": QUESTION, "session_id": None})
            if follow_up:
                first_id = first.json()["session_id"]
                second = await client.post("/api/v1/chat", json={"text": "那个？", "session_id": first_id})
                assert second.json()["session_id"] == first_id and second.json()["turn"] == 2
            return first


def assert_partial(response):
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "answered" and data["turn"] == 1
    assert data["is_mock"] is False and data["sources"][0]["is_mock"] is False
    assert data["sources"][0]["url"] == ARCHIVE["url"]
    answer = data["message"]
    assert "适用于 iPhone" in answer and "未提供屏幕朗读的可靠操作步骤" in answer
    assert all(word not in answer for word in ("安卓", "VoiceOver", "TalkBack", "https://"))
    assert all(step in answer for step in ARCHIVE["steps"])
    return data


def test_partial_stage_uses_source_grounded_model_and_keeps_session_and_provenance():
    requests = []

    def search(request):
        requests.append(request)
        return httpx.Response(200, json={"Code": 0, "Data": {"Items": [source_item()]}})

    knowledge_settings = KnowledgeSettings(access_secret=uuid4().hex, mode="zhihu", max_retries=0)
    engine = KnowledgeService(knowledge_settings)
    engine.primary = ZhihuSearchProvider(knowledge_settings, transport=httpx.MockTransport(search))

    async def choose(request, body, payload):
        assert body["response_format"] == {"type": "json_object"}
        assert payload["missing_topics"] == ["屏幕朗读"]
        assert [step["excerpt"] for step in payload["steps"]] == ARCHIVE["steps"]
        assert {step["url"] for step in payload["steps"]} == {ARCHIVE["url"]}
        return mocked_chat_completion('{"step_ids":[1,2]}')

    app, model_requests = configure_app(choose, knowledge=build_knowledge_service(engine))
    data = assert_partial(asyncio.run(run_chat(app, follow_up=True)))
    assert len(requests) == 1
    first_history, follow_up_history = [payload["history"] for _, payload in model_requests if "history" in payload]
    assert not first_history and [message["role"] for message in follow_up_history] == ["user", "assistant"]
    assert "未提供屏幕朗读的可靠操作步骤" in follow_up_history[1]["content"]
    assert len([1 for _, payload in model_requests if "steps" in payload]) == 2
    assert any("未找到屏幕朗读" in warning for warning in data["warnings"])
    assert not any("暂不可用" in warning for warning in data["warnings"])


@pytest.mark.parametrize("invalid", [
    '{"step_ids":[1,2],"answer":"安卓应开启 TalkBack，再打开 VoiceOver。"}',
    '{"step_ids":[1,3]}',
    '{"step_ids":[1,1]}',
    '{"step_ids":[2,1]}',
    '{"step_ids":[1]}',
    '{"step_ids":[1,true]}',
    '{"step_ids":[1,3],"step_ids":[1,2]}',
    "不是 JSON。请开启读屏。",
])
def test_unverified_model_text_or_order_degrades_to_original_excerpts(invalid):
    async def improper(request, body, payload):
        return mocked_chat_completion(invalid)

    app, calls = configure_app(improper)
    data = assert_partial(asyncio.run(run_chat(app)))
    assert any("回答整理暂不可用" in warning for warning in data["warnings"])
    assert data["message"].index(ARCHIVE["steps"][0]) < data["message"].index(ARCHIVE["steps"][1])
    assert len(calls) == 2


@pytest.mark.parametrize("fault", ["http_500", "network_timeout", "stage_timeout"])
def test_partial_model_failure_falls_back_without_retry(fault):
    async def response(request, body, payload):
        if fault == "http_500":
            return httpx.Response(500, json={"error": "upstream failure"})
        if fault == "network_timeout":
            raise httpx.ReadTimeout("test timeout", request=request)
        await asyncio.sleep(.25)
        return mocked_chat_completion('{"step_ids":[1,2]}')

    app, calls = configure_app(response, config=settings(chat_answer_timeout_seconds=.07))
    data = assert_partial(asyncio.run(run_chat(app)))
    assert any("回答整理暂不可用" in warning for warning in data["warnings"])
    assert len(calls) == 2


def test_turn_timeout_propagates_and_discards_session():
    cancelled = asyncio.Event()

    async def slow(request, body, payload):
        try:
            await asyncio.sleep(.4)
        finally:
            cancelled.set()
        return mocked_chat_completion('{"step_ids":[1,2]}')

    async def scenario():
        app, calls = configure_app(slow, config=settings(chat_turn_timeout_seconds=.12))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client:
                give_up = await client.post("/api/v1/chat", json={"text": QUESTION})
            assert give_up.status_code == 504 and give_up.json()["error"]["code"] == "CHAT_TURN_TIMEOUT"
            await asyncio.wait_for(cancelled.wait(), 1)
            assert not app.state.dialogue.store.sessions and len(calls) == 2

    asyncio.run(scenario())


def test_unattributed_fragments_or_missing_sources_are_never_sent_for_generation():
    async def called(request, body, payload):
        pytest.fail("No reliable excerpts or sources are available for generation")

    evidence = SavedKnowledge().result.model_copy(update={
        "partial_excerpts": [
            SourceExcerpt(source_index=1, text="打开 VoiceOver 再开启安卓 TalkBack。"),
            SourceExcerpt(source_index=9, text=ARCHIVE["steps"][0]),
        ],
    })
    for result in (evidence, KnowledgeResult()):
        app, calls = configure_app(called, knowledge=SavedKnowledge(result=result))
        response = asyncio.run(run_chat(app))
        assert response.status_code == 200 and len(calls) == 1
        data = response.json()
        assert "TalkBack" not in data["message"] and "VoiceOver" not in data["message"]
        if result.results:
            assert "未提供屏幕朗读的可靠操作步骤" in data["message"]
            assert "打开下方来源" in data["message"] and data["sources"][0]["url"] == ARCHIVE["url"]
        else:
            assert not data["sources"] and "没有找到可靠资料" in data["message"]


def test_same_partial_evidence_on_mock_and_real_providers_has_distinct_provenance():
    async def response(request, body, payload):
        return mocked_chat_completion('{"step_ids":[1,2]}')

    real_app, requests = configure_app(response)
    assert_partial(asyncio.run(run_chat(real_app)))
    assert len(requests) == 2
    mock_app = create_app(Settings(), llm=MockLLM(), knowledge=SavedKnowledge())
    data = asyncio.run(run_chat(mock_app)).json()
    assert data["is_mock"] is True and data["sources"][0]["is_mock"] is False
    assert any("本轮未调用回答模型" in note for note in data["warnings"])


def test_full_coverage_still_uses_original_natural_language_answer():
    full = SavedKnowledge().result.model_copy(update={"missing_topics": [], "message": "完整模拟样例"})
    async def full_answer(request, body, payload):
        assert "response_format" not in body and "evidence" in payload
        assert payload["evidence"]["results"][0]["url"] == ARCHIVE["url"]
        assert "steps" not in payload and "partial_excerpts" not in payload["evidence"]
        return mocked_chat_completion("这是覆盖完整时的离线回答。")

    app, requests = configure_app(full_answer, knowledge=SavedKnowledge(result=full))
    response = asyncio.run(run_chat(app))
    assert response.status_code == 200 and response.json()["message"] == "这是覆盖完整时的离线回答。"
    assert len(requests) == 2




def test_partial_source_filter_rejects_cutoff_and_mixed_unsupported_instructions():
    irrelevant = "打开设置调整字体大小，另可开启 VoiceOver。"
    truncated = "打开显示与亮度，然后按照字体大小选项的提示继续…"
    inputs = "".join([ARCHIVE["steps"][0], irrelevant, truncated])

    def fake_search(request):
        return httpx.Response(200, json={"Code": 0, "Data": {"Items": [source_item(snippet=inputs)]}})

    config = KnowledgeSettings(access_secret=uuid4().hex, mode="zhihu", max_retries=0)
    engine = KnowledgeService(config)
    engine.primary = ZhihuSearchProvider(config, transport=httpx.MockTransport(fake_search))

    async def choose(request, body, payload):
        assert [row["excerpt"] for row in payload["steps"]] == [ARCHIVE["steps"][0]]
        return mocked_chat_completion('{"step_ids":[1]}')

    app, requests = configure_app(choose, knowledge=build_knowledge_service(engine))
    data = asyncio.run(run_chat(app)).json()
    assert len(requests) == 2
    assert ARCHIVE["steps"][0] in data["message"] and data["sources"][0]["url"] == ARCHIVE["url"]
    assert "VoiceOver" not in data["message"] and "按照字体大小选项" not in data["message"]
    assert "未提供屏幕朗读的可靠操作步骤" in data["message"]




def test_bad_publisher_cannot_make_answer_point_at_missing_source():
    invalid = source_item() | {
        "ContentID": "bad",
        "Url": "https://zhuanlan.zhihu.com/p/1",
        "AuthorName": "甲" * 2000,
    }

    def fake_search(request):
        return httpx.Response(200, json={
            "Code": 0, "Data": {"Items": [invalid, source_item()]},
        })

    config = KnowledgeSettings(access_secret=uuid4().hex, mode="zhihu", max_retries=0)
    engine = KnowledgeService(config)
    engine.primary = ZhihuSearchProvider(config, transport=httpx.MockTransport(fake_search))

    async def choose(request, body, payload):
        assert all(row["source_index"] == 1 and row["url"] == ARCHIVE["url"] for row in payload["steps"])
        return mocked_chat_completion('{"step_ids":[1,2]}')

    app, requests = configure_app(choose, knowledge=build_knowledge_service(engine))
    data = assert_partial(asyncio.run(run_chat(app)))
    assert len(requests) == 2
    assert [source["url"] for source in data["sources"]] == [ARCHIVE["url"]]
    assert all("来源 2" not in warning for warning in data["warnings"])



def test_intent_prompt_distinguishes_howto_current_information_and_delegated_action():
    async def inspect(request):
        wire = json.loads(request.content)
        prompt = wire["messages"][0]["content"]
        assert "了解原理、功能或如何操作属于 knowledge" in prompt
        assert "查询通知、时间、地点等具体信息属于 information" in prompt
        assert "要求助手代为执行才属于 service" in prompt
        assert wire["response_format"] == {"type": "json_object"}
        return mocked_chat_completion(json.dumps(BASE_INTENT))

    cfg = settings()
    service = OpenAICompatibleLLM(cfg, httpx.MockTransport(inspect))
    result = asyncio.run(service.analyze(QUESTION, [], None))
    assert result.category == "knowledge" and result.query == QUESTION and not result.needs_confirmation

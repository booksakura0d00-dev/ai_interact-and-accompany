"""Network and provenance checks for the configured Zhihu search path."""
import asyncio
import json
from time import perf_counter, time

import httpx
import pytest

from app.config import Settings as AppSettings
from app.core.errors import AppError
from app.core.llm.mock import MockLLM
from app.core.llm.provider import OpenAICompatibleLLM
from app.integrations.knowledge import ZhihuKnowledgeService
from app.integrations.knowledge.config import Settings
from app.integrations.knowledge.providers.zhihu_search import ZhihuSearchProvider
from app.integrations.knowledge.service import KnowledgeService
from app.main import create_app
from app.schemas.knowledge import KnowledgeQuery
from scripts.verify_knowledge_sources import compare_chat_sources

PHONE = "手机字体怎么调大？"
QUERY = KnowledgeQuery(query=PHONE)
DEMO_URL = "https://www.gov.cn/zhengce/zhengceku/2021-04/13/content_5599225.htm"
SOURCE_URL = "https://WWW.ZHIHU.COM:443/question/50/answer/10?utm_medium=openapi_platform&view=full#quote"
SECRET = "test-secret-never-log"


def item(url=SOURCE_URL, *, author="作者甲"):
    return {
        "Title": "如何调大手机字体？", "ContentText": "可以在手机的显示设置中调大字体。",
        "Url": url, "AuthorName": author, "ContentID": url,
    }


def search_response(*items):
    return httpx.Response(200, json={"Code": 0, "Message": "OK", "Data": {"Items": list(items)}})


def with_transport(handler, *, mode="zhihu", retries=0, transport=None):
    config = Settings(mode=mode, access_secret=SECRET, max_retries=retries)
    engine = KnowledgeService(config)
    engine.primary = ZhihuSearchProvider(config, transport=transport or httpx.MockTransport(handler))
    return ZhihuKnowledgeService(engine), engine


def test_zhihu_payload_and_original_url_reach_answer_and_chat(monkeypatch):
    monkeypatch.setenv("SPEECH_MODE", "mock")
    intent = {"category": "knowledge", "summary": "调整手机字号", "query": PHONE, "confidence": 1}
    received = []
    requests = []

    def lookup(request):
        requests.append(request.method)
        assert request.method == "GET"
        assert request.url.host == "developer.zhihu.com" and request.url.path == "/api/v1/content/zhihu_search"
        assert request.url.params["Query"] == PHONE and request.url.params["Count"] == "3"
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        assert abs(int(request.headers["x-request-timestamp"]) - time()) < 30
        return search_response(item())

    def model(request):
        wire = json.loads(request.content)
        content = json.loads(wire["messages"][-1]["content"])
        if "history" in content:
            assert wire["response_format"] == {"type": "json_object"}
            response = json.dumps(intent, ensure_ascii=False)
        else:
            assert "response_format" not in wire
            received.extend(content["evidence"]["results"])
            response = "请在手机显示设置里调大字号。"
        return httpx.Response(200, json={"choices": [{"message": {"content": response}, "finish_reason": "stop"}]})

    async def scenario():
        config = AppSettings(llm_mode="openai_compatible", llm_model="fixture-model",
                             llm_api_key="fake-model-credential", llm_json_mode=True)
        llm = OpenAICompatibleLLM(config, httpx.MockTransport(model))
        knowledge, _ = with_transport(lookup)
        app = create_app(config, llm=llm, knowledge=knowledge)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client:
                response = await client.post("/api/v1/chat", json={"text": PHONE})
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "answered" and data["is_mock"] is False
        assert data["sources"] == received
        (source,) = data["sources"]
        assert source["url"] == SOURCE_URL and source["source_name"] == "知乎站内 · 作者甲"
        assert source["is_mock"] is False and not data["warnings"]
        assert requests == ["GET"]

    asyncio.run(scenario())


def test_empty_success_does_not_fall_back_in_auto_mode():
    calls = []

    def empty(request):
        calls.append(request)
        return search_response()

    service, _ = with_transport(empty, mode="auto")
    result = asyncio.run(service.search(QUERY))
    assert result.results == [] and "没有找到" in result.message
    assert "演示资料" not in result.message and len(calls) == 1


def test_bad_urls_are_filtered_before_ranking_and_do_not_surface_as_sources():
    invalid = [
        "javascript:alert(1)", "https:///missing-host", "https://writer:secret@www.zhihu.com/post/5",
        "https://www.zhihu.com:90000/post/5", "https://www.zhihu.com\\@evil.example/path",
        "https://www.zhihu.com/a\nb",
    ]
    service, _ = with_transport(lambda r: search_response(*(item(url) for url in invalid), item()))
    result = asyncio.run(service.search(QUERY))
    assert [source.url for source in result.results] == [SOURCE_URL]


def test_normalized_duplicate_retains_first_original_and_same_title_at_distinct_url():
    duplicate = item("https://www.zhihu.com/question/50/answer/10?view=full&utm_source=second", author="作者乙")
    duplicate["Title"] = "手机字体设置文章"
    separate = "https://www.zhihu.com/question/50/answer/10?view=short"
    service, _ = with_transport(lambda r: search_response(item(), duplicate, item(separate, author="作者丙")))
    result = asyncio.run(service.search(QUERY))
    assert [(row.url, row.source_name) for row in result.results] == [
        (SOURCE_URL, "知乎站内 · 作者甲"), (separate, "知乎站内 · 作者丙"),
    ]


def test_chat_source_verifier_uses_url_and_reports_display_publisher_drift_separately():
    variants = [
        ("HTTPS://WWW.GOV.CN:443/zhengce/zhengceku/2021-04/13/content_5599225.htm?utm_source=test#p",
         "演示资料（非实时知乎）· 工信部"),
        (DEMO_URL, "演示资料（非实时知乎）· 展示名与机构名不同"),
        (DEMO_URL, "知乎站内 · 工信部"),
        (DEMO_URL.replace("5599225", "5599226"), "工信部"),
        (DEMO_URL + "?edition=other", "工信部"),
        (DEMO_URL.replace("https", "http", 1), "工信部"),
        ("https://user@www.gov.cn/zhengce/zhengceku/2021-04/13/content_5599225.htm", "工信部"),
        (None, "工信部"),
    ]
    checks = compare_chat_sources(
        [{"url": url, "source_name": publisher} for url, publisher in variants],
        [{"url": DEMO_URL, "publisher": "工信部", "id": "curated-app-senior-mode"}],
    )
    assert [c["url_matches_reference"] for c in checks] == [True, True, True, False, False, False, False, False]
    assert [c["publisher_matches"] for c in checks] == [True, False, True, None, None, None, None, None]
    assert [c["reference_id"] for c in checks] == ["curated-app-senior-mode"] * 3 + [None] * 5
    assert all(not row["url_valid"] for row in checks[-2:])


@pytest.mark.parametrize("status, code, outcome, public_status, retryable, calls_expected", [
    (429, 90001, "RATE_LIMITED", 503, True, 1),
    (429, 30002, "QUOTA_EXHAUSTED", 503, False, 1),
    (500, None, "UPSTREAM_ERROR", 503, True, 2),
    (401, 20001, "AUTH_FAILED", 503, False, 1),
    (200, 20001, "AUTH_FAILED", 503, False, 1),
])
def test_search_failure_contract_is_redacted_and_retries_only_when_allowed(
    status, code, outcome, public_status, retryable, calls_expected,
):
    requests = []

    def lookup(request):
        requests.append(request)
        return httpx.Response(status, json={"Code": code, "Message": SECRET})

    service, engine = with_transport(lookup, retries=1)
    envelope = engine.search(PHONE, 3)
    assert not envelope["ok"] and envelope["error"]["code"] == outcome
    assert SECRET not in json.dumps(envelope) and len(requests) == calls_expected
    with pytest.raises(AppError) as raised:
        asyncio.run(service.search(QUERY))
    error = raised.value
    assert (error.code, error.status_code, error.retryable) == ("KNOWLEDGE_UNAVAILABLE", public_status, retryable)
    assert SECRET not in error.message and len(requests) == 2 * calls_expected


def test_connect_timeout_can_fall_back_only_when_configured():
    calls = []

    def timeout(request):
        calls.append(request.extensions["timeout"])
        raise httpx.ConnectTimeout(SECRET, request=request)

    strict, _ = with_transport(timeout)
    with pytest.raises(AppError) as raised:
        asyncio.run(strict.search(QUERY))
    assert raised.value.code == "KNOWLEDGE_TIMEOUT" and raised.value.status_code == 504
    assert SECRET not in raised.value.message

    auto, _ = with_transport(timeout, mode="auto")
    response = asyncio.run(auto.search(QUERY))
    assert len(response.results) == 1 and response.results[0].url == DEMO_URL
    assert response.results[0].source_name.startswith("演示资料（非实时知乎）")
    assert "知乎检索暂不可用" in response.message
    assert calls == [{"connect": 8, "read": 8, "write": 8, "pool": 8}] * 2


def test_three_second_chat_budget_cancels_stream_and_leaves_no_late_result(monkeypatch):
    monkeypatch.setenv("SPEECH_MODE", "mock")

    async def scenario():
        polls = []
        requests = []
        stream_closed, transport_closed = asyncio.Event(), asyncio.Event()

        class SlowChunks(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(20):
                    polls.append(1)
                    yield b" "
                    await asyncio.sleep(.25)
                yield json.dumps({"Code": 0, "Data": {"Items": [item()]}}).encode()

            async def aclose(self):
                stream_closed.set()

        class TrackedTransport(httpx.MockTransport):
            async def aclose(self):
                transport_closed.set()

        def lookup(request):
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(200, stream=SlowChunks())
            return search_response(item())

        knowledge, engine = with_transport(lookup, mode="auto", retries=1, transport=TrackedTransport(lookup))
        app = create_app(AppSettings(chat_knowledge_timeout_seconds=3), llm=MockLLM(), knowledge=knowledge)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client:
                started = perf_counter()
                response = await asyncio.wait_for(client.post("/api/v1/chat", json={"text": PHONE}), timeout=5)
                elapsed = perf_counter() - started
                assert (response.status_code, response.json()["error"]["code"]) == (504, "KNOWLEDGE_TIMEOUT")
                assert 2.9 <= elapsed < 4.2
                await asyncio.wait_for(stream_closed.wait(), timeout=1)
                await asyncio.wait_for(transport_closed.wait(), timeout=1)
                assert len(polls) > 5 and len(requests) == 1
                assert not engine._cache and not app.state.dialogue.store.sessions
                same_query = await client.post("/api/v1/chat", json={"text": PHONE})
                assert same_query.status_code == 200 and same_query.json()["turn"] == 1
                assert same_query.json()["sources"][0]["url"] == SOURCE_URL and len(requests) == 2

    asyncio.run(scenario())

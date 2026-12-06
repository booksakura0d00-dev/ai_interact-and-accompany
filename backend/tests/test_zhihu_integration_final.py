"""Offline retrieval quality, routing, and provenance acceptance."""
import asyncio
import json
import logging
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings as AppSettings
from app.core.errors import AppError
from app.core.llm.mock import MockLLM
from app.core.llm.provider import OpenAICompatibleLLM
from app.integrations.knowledge import build_knowledge_service
from app.integrations.knowledge.config import Settings
from app.integrations.knowledge.mock import MockKnowledgeService
from app.integrations.knowledge.providers.zhihu_search import ZhihuSearchProvider
from app.integrations.knowledge.service import KnowledgeService
from app.main import create_app
from app.schemas.knowledge import KnowledgeQuery

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "zhihu_relevance.json"
CASES = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))["cases"]
TOPICS = "老年人使用智能手机时，如何开启字体放大和屏幕朗读功能？"
PHONE = "手机字体怎么调大"
FONTS = CASES[0]["high"]
SCREEN = CASES[1]["high"]
LOGGER = "uvicorn.error.knowledge"


def zhihu_response(items):
    return httpx.Response(200, json={"Code": 0, "Data": {"Items": items}})


def configured(handler, *, mode="zhihu", ttl=0, retries=0, transport=None, **options):
    settings = Settings(access_secret=uuid4().hex, mode=mode, max_retries=retries, cache_ttl_s=ttl, **options)
    provider = ZhihuSearchProvider(settings, transport=transport or httpx.MockTransport(handler))
    engine = KnowledgeService(settings)
    engine.primary = provider
    return build_knowledge_service(engine), settings


def records(caplog, logger=LOGGER):
    return [json.loads(row.message) for row in caplog.records if row.name == logger]


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
@pytest.mark.parametrize("variant", ["mixed", "irrelevant", "empty"])
def test_zhihu_fixture_quality(case, variant):
    rows = case["empty"] if variant == "empty" else [case["irrelevant"]]
    if variant == "mixed":
        rows += [case["partial"], case["high"]]
    calls = []

    def search(request):
        calls.append(request)
        return zhihu_response(rows)

    service, _ = configured(search)
    result = asyncio.run(service.search(KnowledgeQuery(query=case["query"])))
    assert len(calls) == 1
    assert calls[0].url.params["Query"] == case["query"] and calls[0].url.params["Count"] == "3"
    if variant == "mixed":
        assert [source.url for source in result.results] == [case["high"]["Url"], case["partial"]["Url"]]
        assert all(source.source_name.startswith("知乎站内 · ") and not source.is_mock for source in result.results)
        assert result.provider_kind == "zhihu" and not result.is_mock
    else:
        assert not result.results and "没有找到" in result.message


def shopping_noise():
    return [{
        "Title": title,
        "ContentText": "这款智能手机适合老人和长辈，拥有长续航和高性能。支持字体放大。",
        "Url": f"https://www.zhihu.com/question/911000/answer/{index}?utm_medium=openapi_platform",
        "ContentID": str(index),
    } for index, title in enumerate([
        "一加手机送长辈：长续航强性能外加 ColorOS",
        "2025 年长辈手机选购推荐攻略",
        "有哪些配置出色且适合父母用的手机推荐？",
    ], 1)]


class CaptureLLM(MockLLM):
    def __init__(self):
        self.answer_count = 0

    async def answer(self, query, evidence):
        self.answer_count += 1
        return await super().answer(query, evidence)


@pytest.mark.parametrize("shape", ["both", "only_font", "only_noise"])
def test_multitopic_chat_one_zhihu_get_and_truthful_coverage(shape, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    caplog.set_level(logging.INFO, logger="uvicorn.error.chat")
    font_for_android = FONTS | {"Title": "安卓手机字体放大操作步骤"}
    extra_font = font_for_android | {
        "Title": "安卓字体大小设置教程", "Url": FONTS["Url"].replace("/100?", "/199?"),
    }
    candidates = shopping_noise()
    if shape != "only_noise":
        candidates += [font_for_android, extra_font]
    if shape == "both":
        candidates.append(SCREEN)
    # An unrelated voice assistant can advertise "语音反馈" even when it has no screen reader.
    candidates.append(CASES[2]["irrelevant"])
    requests = []

    def upstream(request):
        requests.append(request)
        return zhihu_response(candidates)

    service, settings = configured(upstream)
    llm = CaptureLLM()
    app = create_app(AppSettings(), llm=llm, knowledge=service)
    with TestClient(app) as client:
        request_body = {"text": TOPICS, "session_id": None}
        headers = {"Idempotency-Key": "multitopic-key"}
        first = client.post("/api/v1/chat", json=request_body, headers=headers)
        assert first.status_code == 200 and first.json()["turn"] == 1
        response = first.json()
        assert response["session_id"] and response["intent"]["query"] == TOPICS
        assert client.post("/api/v1/chat", json=request_body, headers=headers).content == first.content

    (req,) = requests
    assert req.method == "GET" and req.url.host == "developer.zhihu.com"
    assert req.url.path == "/api/v1/content/zhihu_search"
    assert req.url.params["Query"] == f"字体放大 屏幕朗读 {TOPICS}" and req.url.params["Count"] == "10"
    assert req.headers["authorization"] == f"Bearer {settings.access_secret}"
    assert req.headers["x-request-timestamp"].isdigit()
    assert response["is_mock"] and any("对话模型" in value for value in response["warnings"])
    assert not any("知识检索使用 Mock" in value for value in response["warnings"])
    if shape == "both":
        assert [item["url"] for item in response["sources"]] == [FONTS["Url"], SCREEN["Url"]]
        assert all(item["is_mock"] is False for item in response["sources"])
        assert llm.answer_count == 1 and "【Mock 回答模式】" in response["message"]
        assert any("来源 1 对应字体放大" in value and "来源 2 对应屏幕朗读" in value for value in response["warnings"])
    elif shape == "only_font":
        assert [item["url"] for item in response["sources"]] == [FONTS["Url"], extra_font["Url"]]
        assert llm.answer_count == 0 and "未找到屏幕朗读的可靠资料" in response["message"]
        assert any("检索仅覆盖字体放大" in value for value in response["warnings"])
    else:
        assert response["sources"] == [] and "没有找到" in response["message"]
        assert llm.answer_count == 0

    (row,) = records(caplog)
    assert row["provider_name"] == "zhihu_search" and row["provider_mode"] == "zhihu"
    assert row["transport"] == "injected" and row["outcome"] == "ok"
    assert row["upstream_http_status"] == 200 and row["response_received"]
    assert row["target_host"] == "developer.zhihu.com" and row["target_path"] == req.url.path
    assert row["request_bytes"] == len(req.url.raw_path) and row["response_bytes"] > 0
    assert row["retry_count"] == 0 and row["elapsed_ms"] >= 0
    turns = [stage for stage in records(caplog, "uvicorn.error.chat") if stage["stage"] == "turn"]
    assert row["correlation_id"] == turns[0]["correlation_id"] != turns[1]["correlation_id"]
    assert all(value not in caplog.text for value in (settings.access_secret, TOPICS, "Authorization", "Query="))


def test_mock_tag_combinations_and_unrelated_modules(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    intent = {"category": "knowledge", "summary": "调整手机字号", "query": PHONE, "confidence": 1}

    def model(request):
        wire = json.loads(request.content)
        content = json.loads(wire["messages"][-1]["content"])
        message = json.dumps(intent) if "history" in content else "请到显示设置调整字号。"
        return httpx.Response(200, json={"choices": [{"message": {"content": message}, "finish_reason": "stop"}]})

    config = AppSettings(llm_mode="openai_compatible", llm_api_key=uuid4().hex, llm_model="test-model",
                         document_llm_mode="mock")
    llm = OpenAICompatibleLLM(config, httpx.MockTransport(model))
    for knowledge, expected_mock in ((MockKnowledgeService(), True), (build_knowledge_service(KnowledgeService(
        Settings(mode="curated")
    )), False)):
        with TestClient(create_app(config, llm=llm, knowledge=knowledge)) as client:
            response = client.post("/api/v1/chat", json={"text": PHONE}).json()
            assert client.get("/api/v1/speech/capabilities").json()["is_mock"]
        assert response["is_mock"] is expected_mock
        assert "对话模型使用 Mock" not in " ".join(response["warnings"])
        assert any("知识检索使用 Mock" in warning for warning in response["warnings"]) is expected_mock
    assert [(row["provider_name"], row["provider_mode"], row["upstream_http_status"]) for row in records(caplog)] == [
        ("mock_knowledge", "mock", None), ("curated_demo", "curated", None),
    ]


def test_retry_cache_and_log_redaction(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    caplog.set_level(logging.INFO, logger="httpx")
    body_marker = uuid4().hex
    attempts = []

    def upstream(request):
        attempts.append(request)
        if len(attempts) == 1:
            return httpx.Response(500, json={"Message": body_marker})
        return zhihu_response([FONTS])

    service, settings = configured(upstream, ttl=30, retries=1)
    query = KnowledgeQuery(query=PHONE)
    first = asyncio.run(service.search(query))
    cached = asyncio.run(service.search(query))
    assert not first.cache_hit and cached.cache_hit and cached.results == first.results
    assert len(attempts) == 2
    request_log, cache_log = records(caplog)
    assert request_log["retry_count"] == 1 and request_log["upstream_http_status"] == 200
    assert cache_log["outcome"] == "cache_hit" and cache_log["transport"] == "cache"
    assert cache_log["response_received"] is False and cache_log["request_bytes"] == 0
    assert not any(value in caplog.text for value in (settings.access_secret, PHONE, body_marker, "?Query="))


@pytest.mark.parametrize("mode", ["auto", "zhihu"])
def test_strict_and_auto_failures_are_visible_as_distinct_traces(mode, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)

    def denied(request):
        return httpx.Response(429, json={"Code": 30002})

    service, _ = configured(denied, mode=mode, retries=1)
    if mode == "zhihu":
        with pytest.raises(AppError) as exc:
            asyncio.run(service.search(KnowledgeQuery(query=PHONE)))
        assert exc.value.code == "KNOWLEDGE_UNAVAILABLE"
    else:
        result = asyncio.run(service.search(KnowledgeQuery(query=PHONE)))
        assert result.provider_kind == "curated" and "暂不可用" in result.message
    rows = records(caplog)
    error = rows[0]
    assert error["outcome"] == "error" and error["error_code"] == "QUOTA_EXHAUSTED"
    assert error["upstream_http_status"] == 429 and error["retry_count"] == 0
    assert [row["provider_name"] for row in rows] == (["zhihu_search"] if mode == "zhihu" else ["zhihu_search", "curated_demo"])


def test_search_rejects_nonofficial_target_before_sending_credentials(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    fake_host = "https://third-party.invalid"
    service, settings = configured(lambda req: pytest.fail("A request escaped validation"), base_url=fake_host)
    with pytest.raises(AppError) as exc:
        asyncio.run(service.search(KnowledgeQuery(query=PHONE)))
    assert exc.value.code == "KNOWLEDGE_UNAVAILABLE"
    (row,) = records(caplog)
    assert row["outcome"] == "error" and row["error_code"] == "UPSTREAM_REJECTED"
    assert row["target_host"] is None and row["request_bytes"] == 0 and not row["response_received"]
    assert fake_host not in caplog.text and settings.access_secret not in caplog.text


def test_deadline_logs_received_headers_cancels_stream_and_rolls_back(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)

    async def scenario():
        closed = asyncio.Event()

        class Slow(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"{"
                await asyncio.sleep(10)

            async def aclose(self):
                closed.set()

        service, _ = configured(lambda req: httpx.Response(200, stream=Slow()))
        app = create_app(AppSettings(chat_knowledge_timeout_seconds=.09), knowledge=service)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client:
                response = await client.post("/api/v1/chat", json={"text": PHONE})
                assert response.status_code == 504 and response.json()["error"]["code"] == "KNOWLEDGE_TIMEOUT"
                await asyncio.wait_for(closed.wait(), 1)
                assert not app.state.dialogue.store.sessions
        (event,) = records(caplog)
        assert event["outcome"] == "timeout" and event["error_code"] == "StageDeadlineExceeded"
        assert event["upstream_http_status"] == 200 and event["response_received"] and event["response_bytes"] == 1

    asyncio.run(scenario())



def test_multitopic_zhihu_and_deepseek_protocols_forward_coverage_without_mocking_chat():
    query = "三星安卓手机的字体放大与屏幕朗读怎么设置？"
    intent = {"category": "knowledge", "summary": "三星安卓手机无障碍设置", "query": query, "confidence": .98}
    font = FONTS | {"Title": "三星安卓手机字体放大指南"}
    outbound = []
    sent_evidence = []

    def zhihu(request):
        outbound.append(request.url.params["Query"])
        return zhihu_response([SCREEN, font])

    def deepseek(request):
        wire = json.loads(request.content)
        content = json.loads(wire["messages"][-1]["content"])
        if "history" in content:
            assert wire["response_format"] == {"type": "json_object"}
            message = json.dumps(intent)
        else:
            assert content["query"] == query and "response_format" not in wire
            sent_evidence.append(content["evidence"])
            message = "字体大小可在显示设置修改。屏幕朗读请在无障碍设置里开启 TalkBack。"
        return httpx.Response(200, json={"choices": [{"message": {"content": message}, "finish_reason": "stop"}]})

    cfg = AppSettings(llm_mode="openai_compatible", llm_api_key=uuid4().hex, llm_model="offline-protocol-test",
                      document_llm_mode="mock", llm_json_mode=True)
    service, _ = configured(zhihu)
    llm = OpenAICompatibleLLM(cfg, httpx.MockTransport(deepseek))
    with TestClient(create_app(cfg, llm=llm, knowledge=service)) as client:
        response = client.post("/api/v1/chat", json={"text": query})
    assert response.status_code == 200
    data = response.json()
    [evidence] = sent_evidence
    assert outbound == [f"字体放大 屏幕朗读 {query}"]
    assert data["sources"] == evidence["results"]
    assert data["is_mock"] is False and evidence["is_mock"] is False
    assert "检索覆盖" in evidence["message"] and "来源 1 对应" in evidence["message"]
    assert data["warnings"] == [evidence["message"]]


def test_missing_credentials_in_strict_mode_does_not_enter_transport_or_curated(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    config = Settings(mode="zhihu")
    engine = KnowledgeService(config)
    engine.primary = ZhihuSearchProvider(config, transport=httpx.MockTransport(
        lambda req: pytest.fail("Strict Zhihu without credentials must not send a request"),
    ))
    with pytest.raises(AppError) as exc:
        asyncio.run(build_knowledge_service(engine).search(KnowledgeQuery(query=PHONE)))
    assert exc.value.code == "KNOWLEDGE_UNAVAILABLE"
    (event,) = records(caplog)
    assert event["error_code"] == "NOT_CONFIGURED" and event["target_host"] is None
    assert event["request_bytes"] == 0 and not event["response_received"]

import asyncio
import json
import httpx
import pytest
from app.config import Settings
from app.core.errors import AppError
from app.core.llm.provider import OpenAICompatibleLLM
from app.schemas.chat import Message
from app.schemas.knowledge import KnowledgeResult, Source


def config(**overrides):
    values = dict(llm_mode="openai_compatible", llm_api_key="synthetic-test-key",
                  llm_base_url="https://api.deepseek.com", llm_model="deepseek-flash",
                  llm_json_mode=True, llm_thinking="disabled", llm_max_tokens=4096)
    return Settings(**{**values, **overrides})


INTENT = {"category": "information", "summary": "社区活动", "confidence": .9, "query": "查询周日社区活动"}


@pytest.mark.parametrize("thinking", ["disabled", "enabled", "default"])
def test_deepseek_analyze_and_answer_protocol(thinking):
    requests = []
    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        assert body["model"] == "deepseek-flash" and body["max_tokens"] == 4096
        if thinking == "default":
            assert "thinking" not in body
        else:
            assert body["thinking"] == {"type": thinking}
        assert "extra_body" not in body
        if len(requests) == 1:
            assert body["response_format"] == {"type": "json_object"}
            system = body["messages"][0]["content"]
            assert "json" in system and "needs_confirmation" in system
            payload = json.loads(body["messages"][1]["content"])
            assert payload["history"][0]["content"] == "查询周日社区活动"
            content = json.dumps(INTENT)
        else:
            assert "response_format" not in body
            assert json.loads(body["messages"][1]["content"])["evidence"]["is_mock"]
            content = "这是模拟资料，活动安排需要核实。"
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": content, "reasoning_content": "not exposed"}}]})
    async def run():
        provider = OpenAICompatibleLLM(config(llm_thinking=thinking), httpx.MockTransport(handler))
        result = await provider.analyze("那个活动", [Message(role="user", content="查询周日社区活动")], "查询周日社区活动")
        assert result.query == INTENT["query"]
        evidence = KnowledgeResult(is_mock=True, results=[Source(title="模拟资料", snippet="活动安排待核实", source_name="人工", is_mock=True)])
        answer = await provider.answer(result.query, evidence)
        assert "模拟资料" in answer and "not exposed" not in answer
    asyncio.run(run())


@pytest.mark.parametrize("content,finish,code", [
    (json.dumps(INTENT), "length", "LLM_OUTPUT_TRUNCATED"),
    ("截断的中文回答", "length", "LLM_OUTPUT_TRUNCATED"),
    ("", "stop", "LLM_INVALID_RESPONSE"),
    ("   ", "stop", "LLM_INVALID_RESPONSE"),
    (None, "stop", "LLM_INVALID_RESPONSE"),
    ("not json", "stop", "LLM_INVALID_RESPONSE"),
    ("{}", "stop", "LLM_INVALID_RESPONSE"),
    (json.dumps(INTENT), "content_filter", "LLM_INVALID_RESPONSE"),
])
def test_bad_output_is_not_accepted(content, finish, code):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"choices": [{
        "finish_reason": finish, "message": {"content": content}}]}))
    with pytest.raises(AppError) as error:
        asyncio.run(OpenAICompatibleLLM(config(), transport).analyze("测试", [], None))
    assert error.value.code == code


@pytest.mark.parametrize("status,retryable", [(400, False), (401, False), (402, False), (429, True), (500, True), (503, True)])
def test_upstream_errors_do_not_expose_body_or_retry(status, retryable):
    calls = []
    def handler(request):
        calls.append(1)
        return httpx.Response(status, text="sensitive upstream body")
    with pytest.raises(AppError) as error:
        asyncio.run(OpenAICompatibleLLM(config(), httpx.MockTransport(handler)).analyze("测试", [], None))
    assert error.value.code == "LLM_UNAVAILABLE" and error.value.retryable is retryable
    assert "sensitive" not in str(error.value) and len(calls) == 1


def test_timeout_no_retry_or_fallback():
    calls = []
    def handler(request):
        calls.append(1)
        raise httpx.ReadTimeout("sensitive transport detail", request=request)
    with pytest.raises(AppError) as error:
        asyncio.run(OpenAICompatibleLLM(config(), httpx.MockTransport(handler)).analyze("测试", [], None))
    assert error.value.code == "LLM_TIMEOUT" and len(calls) == 1
    assert "sensitive" not in str(error.value)


def test_thinking_and_token_environment(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "mock")
    monkeypatch.setenv("LLM_THINKING", "disabled")
    monkeypatch.setenv("LLM_MAX_TOKENS", "4096")
    settings = Settings.from_env()
    assert settings.llm_thinking == "disabled" and settings.llm_max_tokens == 4096

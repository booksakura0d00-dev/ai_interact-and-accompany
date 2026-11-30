import asyncio
import json
import httpx
import pytest
from pydantic import ValidationError
from app.config import Settings
from app.core.errors import AppError
from app.core.llm.provider import OpenAICompatibleLLM


def settings(**kwargs):
    return Settings(llm_mode="openai_compatible", llm_api_key="test-placeholder", llm_model="test-model", **kwargs)


def test_provider_request_and_schema():
    def handler(request):
        assert str(request.url) == "https://api.openai.com/v1/chat/completions"
        body = json.loads(request.content)
        assert body["model"] == "test-model" and "response_format" not in body
        data = {"category": "information", "summary": "社区活动", "confidence": .9, "query": "社区活动"}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data)}}]})
    provider = OpenAICompatibleLLM(settings(), httpx.MockTransport(handler))
    assert asyncio.run(provider.analyze("社区活动", [], None)).query == "社区活动"


@pytest.mark.parametrize("kind,code", [("timeout", "LLM_TIMEOUT"), ("auth", "LLM_UNAVAILABLE"), ("json", "LLM_INVALID_RESPONSE"), ("schema", "LLM_INVALID_RESPONSE"), ("empty", "LLM_INVALID_RESPONSE")])
def test_provider_failures_sanitized(kind, code):
    def handler(request):
        if kind == "timeout":
            raise httpx.ReadTimeout("sensitive-test-value", request=request)
        if kind == "auth":
            return httpx.Response(401, text="sensitive-test-value")
        if kind == "json":
            return httpx.Response(200, text="not json")
        content = "{}" if kind == "schema" else ""
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
    with pytest.raises(AppError) as error:
        asyncio.run(OpenAICompatibleLLM(settings(), httpx.MockTransport(handler)).analyze("文字", [], None))
    assert error.value.code == code and "sensitive-test-value" not in str(error.value)


def test_configuration_fail_fast_and_secret_repr():
    with pytest.raises(ValidationError):
        Settings(llm_mode="openai_compatible")
    with pytest.raises(ValidationError):
        settings(llm_base_url="http://remote.example/v1")
    assert "test-placeholder" not in repr(settings())


def test_environment_overrides_dotenv(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "mock")
    monkeypatch.setenv("SESSION_MAX_COUNT", "12")
    monkeypatch.setenv("CORS_ORIGINS", '["http://localhost:3000"]')
    config = Settings.from_env()
    assert config.session_max_count == 12 and config.cors_origins == ["http://localhost:3000"]

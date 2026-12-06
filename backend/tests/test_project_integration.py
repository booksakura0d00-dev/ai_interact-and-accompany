"""Application wiring regressions. Every provider used here is local or injected."""
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.integrations.knowledge.config import Settings as KnowledgeSettings
from app.integrations.knowledge.providers.zhihu_search import ZhihuSearchProvider
from app.main import create_app


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_MODE", "curated")
    monkeypatch.setenv("ZHIHU_ACCESS_SECRET", " ")
    monkeypatch.setenv("SPEECH_MODE", "mock")

    def no_network(*args):
        pytest.fail("Offline knowledge verification tried a network call")

    monkeypatch.setattr(ZhihuSearchProvider, "_http_get", no_network)


def test_default_wiring_uses_curated_and_preserves_long_chat(offline):
    with TestClient(create_app(Settings())) as client:
        answer = client.post("/api/v1/chat", json={"text": "手机字体怎么调大"})
        assert answer.status_code == 200
        data = answer.json()
        assert data["status"] == "answered" and data["is_mock"]
        assert data["sources"][0]["url"].startswith("https://")
        assert data["sources"][0]["source_name"].startswith("演示资料")
        assert any("演示资料" in item for item in data["warnings"])

        empty = client.post("/api/v1/chat", json={"text": "查询" + "某" * 1998})
        assert empty.status_code == 200
        assert empty.json()["sources"] == []
        assert "没有找到" in empty.json()["message"]
        pending = client.post("/api/v1/chat", json={"text": "那个", "session_id": empty.json()["session_id"]})
        assert pending.json()["status"] == "needs_clarification"

        capabilities = client.get("/api/v1/speech/capabilities").json()
        assert capabilities["is_mock"] and not capabilities["asr_enabled"]
        spec = client.get("/openapi.json").json()["paths"]
        assert "multipart/form-data" in spec["/api/v1/speech/transcribe"]["post"]["requestBody"]["content"]
        assert set(spec["/api/v1/speech/synthesize"]["post"]["responses"]["200"]["content"]) == {"audio/wav", "audio/mpeg"}
        assert "/api/v1/documents" in spec and "/api/v1/document-chat" in spec


def test_auto_without_credentials_stays_offline(offline, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_MODE", "auto")
    with TestClient(create_app(Settings())) as client:
        data = client.post("/api/v1/chat", json={"text": "养老金领取资格怎么认证"}).json()
    assert data["sources"][0]["source_name"].startswith("演示资料")
    assert any("未配置" in warning for warning in data["warnings"])


def test_explicit_live_config_uses_provider_and_keeps_original_link(offline, monkeypatch):
    fixture = (Path(__file__).parent / "fixtures" / "knowledge_zhihu_search.json").read_bytes()
    original = json.loads(fixture)["Data"]["Items"][0]["Url"]
    calls = []

    def upstream(self, url, headers, timeout):
        assert self.settings.zhihu_configured
        assert headers["Authorization"] == "Bearer fixture-token"
        assert "Query=" in url and "Count=" in url
        calls.append(url)
        return fixture

    monkeypatch.setenv("KNOWLEDGE_MODE", "zhihu")
    monkeypatch.setenv("ZHIHU_ACCESS_SECRET", "fixture-token")
    monkeypatch.setattr(ZhihuSearchProvider, "_http_get", upstream)
    with TestClient(create_app(Settings())) as client:
        for _ in range(2):
            response = client.post("/api/v1/chat", json={"text": "异地就医备案怎么办理"})
            assert response.status_code == 200
            assert response.json()["sources"][0]["url"] == original
    assert len(calls) == 1


@pytest.mark.parametrize("mode, expected_status", [("auto", 200), ("zhihu", 503)])
def test_upstream_failure_does_not_leak_payload(offline, monkeypatch, mode, expected_status):
    monkeypatch.setenv("KNOWLEDGE_MODE", mode)
    monkeypatch.setenv("ZHIHU_ACCESS_SECRET", "fixture-token")
    monkeypatch.setattr(ZhihuSearchProvider, "_http_get", lambda *args: b'{"Code": 20001, "Message": "fixture-token"}')
    with TestClient(create_app(Settings())) as client:
        response = client.post("/api/v1/chat", json={"text": "手机字体怎么调大"})
    assert response.status_code == expected_status
    assert "fixture-token" not in response.text
    if mode == "auto":
        assert response.json()["sources"]
        assert any("检索暂不可用" in warning for warning in response.json()["warnings"])
    else:
        assert response.json()["error"]["code"] == "KNOWLEDGE_UNAVAILABLE"


def test_empty_success_and_bad_upstream_shape_are_distinct(offline, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_MODE", "zhihu")
    monkeypatch.setenv("ZHIHU_ACCESS_SECRET", "fixture-token")
    responses = iter([b'{"Code":0,"Data":{"Items":[]}}', b'{"Code":0,"Data":{"Items":{}}}'])
    monkeypatch.setattr(ZhihuSearchProvider, "_http_get", lambda *args: next(responses))
    with TestClient(create_app(Settings())) as client:
        answer = client.post("/api/v1/chat", json={"text": "手机字体怎么调大"})
        bad = client.post("/api/v1/chat", json={"text": "养老金领取资格怎么认证"})
    assert answer.status_code == 200 and answer.json()["sources"] == []
    assert bad.status_code == 503 and bad.json()["error"]["code"] == "KNOWLEDGE_UNAVAILABLE"


def test_knowledge_env_precedence_does_not_mutate_process(monkeypatch, tmp_path):
    import os

    from app.integrations.knowledge import config

    env_file = tmp_path / ".env"
    env_file.write_text("KNOWLEDGE_MODE=auto\nZHIHU_ACCESS_SECRET=local-only\n", encoding="utf-8")
    monkeypatch.setattr(config, "ENV_CANDIDATES", (env_file,))
    monkeypatch.delenv("ZHIHU_ACCESS_SECRET", raising=False)
    monkeypatch.setenv("KNOWLEDGE_MODE", "curated")
    settings = KnowledgeSettings.from_env()
    assert settings.mode == "curated" and settings.zhihu_configured
    assert "ZHIHU_ACCESS_SECRET" not in os.environ
    assert "local-only" not in repr(settings)


def test_cors_allows_local_frontend_and_exposes_audio_provenance(offline):
    origin = "http://127.0.0.1:5173"
    with TestClient(create_app(Settings())) as client:
        preflight = client.options("/api/v1/speech/synthesize", headers={
            "Origin": origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "Content-Type",
        })
        headers = client.get("/health", headers={"Origin": origin}).headers
        disallowed = client.get("/health", headers={"Origin": "https://unlisted.example"}).headers
    assert preflight.status_code == 200
    assert headers["Access-Control-Allow-Origin"] == origin
    assert headers["Access-Control-Expose-Headers"] == "X-Speech-Is-Mock"
    assert "Access-Control-Allow-Origin" not in disallowed


def test_audio_capability_cannot_exceed_the_upload_contract(offline):
    from app.integrations.speech.base import ASR_MAX_BYTES
    from app.integrations.speech.settings import SpeechSettings

    settings = SpeechSettings(speech_asr_max_bytes=ASR_MAX_BYTES * 2)
    with TestClient(create_app(Settings(), speech_settings=settings)) as client:
        caps = client.get("/api/v1/speech/capabilities").json()
        response = client.post("/api/v1/speech/transcribe", files={
            "audio": ("large.webm", b"X" * (ASR_MAX_BYTES + 1), "audio/webm")
        })
    assert caps["max_audio_bytes"] == ASR_MAX_BYTES
    assert response.status_code == 413 and response.json()["error"]["code"] == "ASR_AUDIO_TOO_LARGE"

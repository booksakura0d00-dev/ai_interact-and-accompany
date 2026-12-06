import asyncio
import io
import json
import wave

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.integrations.speech.base import ASRRequest, TTSRequest, TTSResult
from app.integrations.speech.mock import MockSpeechService
from app.integrations.speech.qwen import QwenSpeechService
from app.integrations.speech.settings import SpeechSettings
from app.main import create_app
from app.schemas.common import ErrorDetail

def pcm_wav(seconds=0.1):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        output.writeframes(b"\x00\x00" * round(seconds * 8000))
    return buffer.getvalue()


WAV = pcm_wav(0.02)
WEBM = b"\x1a\x45\xdf\xa3" + b"webm" + b"\x00" * 24
MP3 = b"ID3\x03\x00\x00\x00" + b"\x00" * 24


def speech_settings(**kwargs):
    base = {
        "speech_mode": "qwen", "speech_api_key": "test-placeholder",
        "speech_asr_base_url": "https://workspace.cn-beijing.maas.aliyuncs.com/api/v1",
    }
    return SpeechSettings(**{**base, **kwargs})


def asr_request(audio=WAV, media_type="audio/wav", language_hint="zh"):
    return ASRRequest(audio=audio, media_type=media_type, language_hint=language_hint)


def run(coro):
    return asyncio.run(coro)


def test_asr_request_shape_and_result():
    calls = []

    def handler(request):
        calls.append(request)
        assert str(request.url).endswith("/services/aigc/multimodal-generation/generation")
        assert request.headers["X-DashScope-SSE"] == "disable"
        body = json.loads(request.content)
        assert body["model"] == "qwen-audio-3.1-asr-flash"
        # format 是官方必填参数，且必须是音频实际格式。
        assert body["parameters"]["format"] == "wav"
        assert body["parameters"]["language_hints"] == ["zh"]
        data = body["input"]["messages"][0]["content"][0]["input_audio"]["data"]
        assert data.startswith("data:audio/wav;base64,")
        return httpx.Response(200, json={"output": {"text": " 社区体检在哪里报名 "}})

    service = QwenSpeechService(speech_settings(), httpx.MockTransport(handler))
    result = run(service.transcribe(asr_request()))
    assert result.text == "社区体检在哪里报名"
    # 供应商不返回整句置信度，契约要求此时填 None 而不是编造数值。
    assert result.confidence is None and result.is_mock is False and result.error is None
    assert len(calls) == 1


@pytest.mark.parametrize("audio,media_type,expected", [
    (WAV, "audio/wav", "wav"), (MP3, "audio/mpeg", "mp3"), (WEBM, "audio/webm", "webm"),
])
def test_asr_declares_real_container_as_format(audio, media_type, expected):
    def handler(request):
        assert json.loads(request.content)["parameters"]["format"] == expected
        return httpx.Response(200, json={"output": {"text": "好"}})

    service = QwenSpeechService(speech_settings(), httpx.MockTransport(handler))
    assert run(service.transcribe(asr_request(audio, media_type))).text == "好"


def test_asr_compatible_protocol_uses_chat_completions_and_asr_options():
    def handler(request):
        assert str(request.url).endswith("/compatible-mode/v1/chat/completions")
        body = json.loads(request.content)
        assert body["model"] == "qwen3-asr-flash" and body["stream"] is False
        # 兼容接口的语种走 asr_options.language（单值），没有 parameters/input 包装。
        assert body["asr_options"] == {"language": "zh"} and "input" not in body
        assert body["messages"][0]["content"][0]["input_audio"]["data"].startswith("data:audio/wav;base64,")
        return httpx.Response(200, json={"choices": [{"message": {"content": "社区体检在哪里报名"}}]})

    service = QwenSpeechService(speech_settings(
        speech_asr_protocol="qwen3_compatible", speech_asr_model="qwen3-asr-flash",
        speech_asr_base_url="https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        speech_tts_base_url="https://workspace.cn-beijing.maas.aliyuncs.com/api/v1",
    ), httpx.MockTransport(handler))
    assert run(service.transcribe(asr_request())).text == "社区体检在哪里报名"


def test_asr_protocol_and_base_url_must_match():
    with pytest.raises(ValidationError):
        speech_settings(speech_asr_protocol="qwen3_compatible")
    with pytest.raises(ValidationError):
        speech_settings(speech_asr_base_url="https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1")


def test_asr_rejects_declared_type_that_contradicts_bytes():
    def handler(request):
        raise AssertionError("声明与实际编码不一致时不应发出请求")

    service = QwenSpeechService(speech_settings(), httpx.MockTransport(handler))
    result = run(service.transcribe(asr_request(audio=WEBM, media_type="audio/wav")))
    assert result.text is None and result.error.code == "ASR_MEDIA_MISMATCH"
    assert "audio/webm" in result.error.message


@pytest.mark.parametrize("audio,code", [
    (b"OggS\x00\x02" + b"\x00" * 24, "ASR_AUDIO_UNREADABLE"),
    (b"\x00\x01\x02\x03nonsense", "ASR_AUDIO_UNREADABLE"),
])
def test_asr_rejects_unsupported_container(audio, code):
    service = QwenSpeechService(speech_settings(), httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    result = run(service.transcribe(ASRRequest(audio=audio, media_type="audio/webm")))
    assert result.error.code == code


def test_asr_oversize_is_rejected_before_upload():
    service = QwenSpeechService(speech_settings(speech_asr_max_bytes=1024), httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    result = run(service.transcribe(asr_request(audio=WAV + b"\x00" * 2048)))
    assert result.error.code == "ASR_AUDIO_TOO_LARGE"


@pytest.mark.parametrize("text", ["", "   "])
def test_asr_empty_transcript_is_an_error_not_an_empty_answer(text):
    service = QwenSpeechService(speech_settings(), httpx.MockTransport(lambda request: httpx.Response(200, json={"output": {"text": text}})))
    result = run(service.transcribe(asr_request()))
    assert result.text is None and result.error.code == "ASR_NO_SPEECH" and result.error.retryable is True


def test_asr_too_long_transcript_is_not_truncated():
    long_text = "啊" * 2500
    service = QwenSpeechService(speech_settings(), httpx.MockTransport(lambda request: httpx.Response(200, json={"output": {"text": long_text}})))
    result = run(service.transcribe(asr_request()))
    assert result.error.code == "ASR_TEXT_TOO_LONG"


@pytest.mark.parametrize("kind,code,retryable", [
    ("timeout", "ASR_TIMEOUT", True),
    ("auth", "ASR_UNAUTHORIZED", False),
    ("rate", "ASR_RATE_LIMITED", True),
    ("server", "ASR_UNAVAILABLE", True),
    ("bad_request", "ASR_REJECTED", False),
    ("network", "ASR_UNAVAILABLE", True),
    ("not_json", "ASR_INVALID_RESPONSE", True),
    ("bad_shape", "ASR_INVALID_RESPONSE", True),
])
def test_asr_failures_are_sanitized(kind, code, retryable):
    def handler(request):
        if kind == "timeout":
            raise httpx.ReadTimeout("sensitive-test-value", request=request)
        if kind == "network":
            raise httpx.ConnectError("sensitive-test-value", request=request)
        if kind == "auth":
            return httpx.Response(401, text="sensitive-test-value")
        if kind == "rate":
            return httpx.Response(429, text="sensitive-test-value")
        if kind == "server":
            return httpx.Response(503, text="sensitive-test-value")
        if kind == "bad_request":
            return httpx.Response(400, text="sensitive-test-value")
        if kind == "not_json":
            return httpx.Response(200, text="sensitive-test-value")
        return httpx.Response(200, json={"output": "sensitive-test-value"})

    service = QwenSpeechService(speech_settings(), httpx.MockTransport(handler))
    result = run(service.transcribe(asr_request()))
    assert result.error.code == code and result.error.retryable is retryable
    assert "sensitive-test-value" not in result.error.message


def test_mock_mode_reports_not_configured_without_calling_provider():
    service = QwenSpeechService(SpeechSettings(), httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    assert run(service.transcribe(asr_request())).error.code == "ASR_NOT_CONFIGURED"
    assert run(service.synthesize(TTSRequest(text="请阅读文字回答"))).error.code == "TTS_NOT_CONFIGURED"


@pytest.mark.parametrize("speed", [0.5, 0.8, 1, 1.5, 2])
def test_tts_returns_audio_bytes_and_passes_numeric_rate(speed):
    def handler(request):
        if request.url.path.endswith("/SpeechSynthesizer"):
            body = json.loads(request.content)
            assert body["model"] == "qwen-audio-3.1-tts-flash"
            assert body["input"]["format"] == "wav" and body["input"]["voice"] == "longanhuan_v3.1"
            # input.rate 是官方的数值语速（0.5~2.0），与契约 speed 同区间，不再用自然语言指令近似。
            assert body["input"]["rate"] == speed
            assert "instruction" not in body["input"]
            return httpx.Response(200, json={"output": {"audio": {"url": "https://sample.oss-cn-beijing.aliyuncs.com/a.wav"}}})
        return httpx.Response(200, content=WAV)

    service = QwenSpeechService(speech_settings(), httpx.MockTransport(handler))
    result = run(service.synthesize(TTSRequest(text="社区体检在卫生服务中心报名", speed=speed)))
    assert result.audio == WAV and result.media_type == "audio/wav" and result.error is None


def test_tts_instruction_is_opt_in_only():
    def handler(request):
        if request.url.path.endswith("/SpeechSynthesizer"):
            assert json.loads(request.content)["input"]["instruction"] == "请讲四川话。"
            return httpx.Response(200, json={"output": {"audio": {"url": "https://sample.oss-cn-beijing.aliyuncs.com/a.wav"}}})
        return httpx.Response(200, content=WAV)

    service = QwenSpeechService(speech_settings(speech_tts_instruction="请讲四川话。"), httpx.MockTransport(handler))
    assert run(service.synthesize(TTSRequest(text="社区体检在卫生服务中心报名"))).error is None


@pytest.mark.parametrize("downloaded,code", [
    (b"", "TTS_EMPTY_AUDIO"),
    (b"<html>not audio</html>", "TTS_AUDIO_UNREADABLE"),
])
def test_tts_rejects_unplayable_download(downloaded, code):
    def handler(request):
        if request.url.path.endswith("/SpeechSynthesizer"):
            return httpx.Response(200, json={"output": {"audio": {"url": "https://sample.oss-cn-beijing.aliyuncs.com/a.wav"}}})
        return httpx.Response(200, content=downloaded)

    service = QwenSpeechService(speech_settings(), httpx.MockTransport(handler))
    assert run(service.synthesize(TTSRequest(text="文字回答"))).error.code == code


def test_tts_oversize_download_is_rejected():
    def handler(request):
        if request.url.path.endswith("/SpeechSynthesizer"):
            return httpx.Response(200, json={"output": {"audio": {"url": "https://sample.oss-cn-beijing.aliyuncs.com/a.wav"}}})
        return httpx.Response(200, content=WAV + b"\x00" * 4096)

    service = QwenSpeechService(speech_settings(speech_tts_max_bytes=1024), httpx.MockTransport(handler))
    assert run(service.synthesize(TTSRequest(text="文字回答"))).error.code == "TTS_AUDIO_TOO_LARGE"


def test_tts_rejects_non_https_audio_url():
    service = QwenSpeechService(speech_settings(), httpx.MockTransport(
        lambda request: httpx.Response(200, json={"output": {"audio": {"url": "http://example-oss.test/a.wav"}}})))
    assert run(service.synthesize(TTSRequest(text="文字回答"))).error.code == "TTS_INVALID_RESPONSE"


def test_speech_configuration_fail_fast_and_secret_repr():
    with pytest.raises(ValidationError):
        SpeechSettings(speech_mode="qwen")
    with pytest.raises(ValidationError):
        speech_settings(speech_asr_base_url="http://remote.example/api/v1")
    with pytest.raises(ValidationError):
        speech_settings(speech_asr_base_url="https://user:pass@remote.example/api/v1")
    assert "test-placeholder" not in repr(speech_settings())


def test_speech_env_overrides(monkeypatch):
    monkeypatch.setenv("SPEECH_MODE", "mock")
    monkeypatch.setenv("SPEECH_TIMEOUT_SECONDS", "12")
    monkeypatch.setenv("SPEECH_ASR_EXTRA_PARAMETERS", '{"keep_dialect": true}')
    config = SpeechSettings.from_env()
    assert config.speech_timeout_seconds == 12 and config.speech_asr_extra_parameters == {"keep_dialect": True}


class StubSpeech:
    """固定返回真实形态音频，用于验证路由而不依赖供应商。"""
    is_mock = False

    def __init__(self, transcript="社区体检在哪里报名"):
        self.transcript = transcript

    async def transcribe(self, request):
        from app.integrations.speech.base import ASRResult
        return ASRResult(text=self.transcript, confidence=None)

    async def synthesize(self, request):
        return TTSResult(audio=WAV, media_type="audio/wav")


def client(speech=None, **speech_kwargs):
    app = create_app(Settings(), speech=speech, speech_settings=SpeechSettings(**speech_kwargs))
    return TestClient(app)


def test_transcribe_route_accepts_multipart_webm_and_returns_editable_text():
    with client(speech=StubSpeech()) as instance:
        response = instance.post(
            "/api/v1/speech/transcribe",
            files={"audio": ("clip.webm", WEBM, "audio/webm;codecs=opus")},
            data={"language_hint": "zh"},
        )
    assert response.status_code == 200
    body = response.json()
    # 只回转写文本，不触发对话编排：识别结果必须先由用户确认或修改。
    assert body == {"text": "社区体检在哪里报名", "confidence": None, "is_mock": False, "error": None}


def test_transcribe_route_surfaces_service_error_as_http_200():
    with client(speech=MockSpeechService()) as instance:
        response = instance.post("/api/v1/speech/transcribe", files={"audio": ("clip.wav", WAV, "audio/wav")})
    assert response.status_code == 200
    body = response.json()
    assert body["text"] is None and body["is_mock"] is True
    assert body["error"]["code"] == "ASR_NOT_CONFIGURED"


@pytest.mark.parametrize("files,data,status,code", [
    ({"audio": ("clip.ogg", b"OggS\x00\x02" + b"\x00" * 16, "audio/ogg")}, {}, 415, "ASR_MEDIA_UNSUPPORTED"),
    ({"audio": ("clip.wav", b"", "audio/wav")}, {}, 422, "ASR_AUDIO_EMPTY"),
    ({"audio": ("clip.bin", WAV, "application/octet-stream")}, {}, 415, "ASR_MEDIA_UNSUPPORTED"),
    ({"audio": ("clip.bin", WAV, "application/octet-stream")}, {"media_type": "audio/wav"}, 200, None),
])
def test_transcribe_route_input_validation(files, data, status, code):
    with client(speech=StubSpeech()) as instance:
        response = instance.post("/api/v1/speech/transcribe", files=files, data=data)
    assert response.status_code == status
    if code:
        assert response.json() == {"status": "error", "error": {"code": code, "message": response.json()["error"]["message"], "retryable": False}}


def test_transcribe_route_rejects_oversize_upload():
    with client(speech=StubSpeech(), speech_asr_max_bytes=1024) as instance:
        response = instance.post("/api/v1/speech/transcribe", files={"audio": ("clip.wav", WAV + b"\x00" * 4096, "audio/wav")})
    assert response.status_code == 413 and response.json()["error"]["code"] == "ASR_AUDIO_TOO_LARGE"


def test_transcribe_route_does_not_create_dialogue_sessions():
    with client(speech=StubSpeech()) as instance:
        instance.post("/api/v1/speech/transcribe", files={"audio": ("clip.wav", WAV, "audio/wav")})
        assert instance.app.state.dialogue.store.sessions == {}


def test_synthesize_route_returns_binary_audio():
    with client(speech=StubSpeech()) as instance:
        response = instance.post("/api/v1/speech/synthesize", json={"text": "社区体检在卫生服务中心报名", "speed": 0.8})
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["cache-control"] == "no-store"
    assert response.content == WAV


def test_synthesize_route_maps_not_configured_to_503():
    with client(speech=MockSpeechService()) as instance:
        response = instance.post("/api/v1/speech/synthesize", json={"text": "文字回答"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "TTS_NOT_CONFIGURED"


@pytest.mark.parametrize("payload", [{"text": ""}, {"text": "正常文本", "speed": 3}, {"speed": 1}, {"text": "正常文本", "extra": 1}])
def test_synthesize_route_rejects_invalid_payload(payload):
    with client(speech=StubSpeech()) as instance:
        response = instance.post("/api/v1/speech/synthesize", json=payload)
    assert response.status_code == 422 and response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_capabilities_declares_mock_mode_honestly():
    with client(speech=MockSpeechService()) as instance:
        body = instance.get("/api/v1/speech/capabilities").json()
    assert body["mode"] == "mock" and body["asr_enabled"] is False and body["is_mock"] is True
    assert body["accepted_media_types"] == ["audio/wav", "audio/mpeg", "audio/webm"]
    assert body["transcript_requires_user_confirmation"] is True


def test_error_detail_shape_matches_http_envelope():
    detail = ErrorDetail(code="ASR_TIMEOUT", message="语音服务响应较慢", retryable=True)
    assert detail.model_dump() == {"code": "ASR_TIMEOUT", "message": "语音服务响应较慢", "retryable": True}



@pytest.fixture
def qwen_environment(monkeypatch):
    # Use only explicit test settings, independent of the developer's real .env.
    for field in SpeechSettings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    monkeypatch.setattr("app.integrations.speech.settings.dotenv_values", lambda *args, **kwargs: {})
    monkeypatch.setenv("SPEECH_MODE", "qwen")
    monkeypatch.setenv("SPEECH_API_KEY", "fixture-speech-key")
    monkeypatch.setenv("SPEECH_ASR_BASE_URL", "https://speech.example.test/api/v1")
    monkeypatch.setenv("KNOWLEDGE_MODE", "curated")

    def fail_client(*args):
        pytest.fail("Application startup or disabled speech attempted to create a provider client")

    monkeypatch.setattr(QwenSpeechService, "_client", fail_client)


@pytest.mark.parametrize(("variable", "value", "field"), [
    ("SPEECH_API_KEY", "", "SPEECH_API_KEY"),
    ("SPEECH_ASR_BASE_URL", "", "SPEECH_ASR_BASE_URL"),
    ("SPEECH_ASR_BASE_URL", "https://credential-canary:sensitive-canary@speech.example.test/api/v1", "SPEECH_ASR_BASE_URL"),
    ("SPEECH_ASR_BASE_URL", "https://[sensitive-canary]/api/v1", "SPEECH_ASR_BASE_URL"),
    ("SPEECH_ASR_BASE_URL", "https://speech.example.test/sensitive-canary", "SPEECH_ASR_BASE_URL"),
    ("SPEECH_ASR_PROTOCOL", "sensitive-canary", "SPEECH_ASR_PROTOCOL"),
    ("SPEECH_ASR_EXTRA_PARAMETERS", '["sensitive-canary"]', "SPEECH_ASR_EXTRA_PARAMETERS"),
    ("SPEECH_ASR_EXTRA_PARAMETERS", 'not-json-sensitive-canary', "SPEECH_ASR_EXTRA_PARAMETERS"),
    ("SPEECH_TTS_SAMPLE_RATE", "sensitive-canary", "SPEECH_TTS_SAMPLE_RATE"),
    ("SPEECH_TTS_MODEL", " ", "SPEECH_TTS_MODEL"),
    ("SPEECH_ASR_MAX_BYTES", "12", "SPEECH_ASR_MAX_BYTES"),
])
def test_invalid_qwen_environment_preserves_app_and_disables_speech(
    qwen_environment, monkeypatch, caplog, variable, value, field,
):
    monkeypatch.setenv(variable, value)
    with TestClient(create_app(Settings())) as instance:
        health = instance.get("/health")
        capabilities = instance.get("/api/v1/speech/capabilities")
        asr = instance.post("/api/v1/speech/transcribe", files={"audio": ("clip.wav", WAV, "audio/wav")})
        tts = instance.post("/api/v1/speech/synthesize", json={"text": "读取文字"})
        chat = instance.post("/api/v1/chat", json={"text": "手机字体怎么调大"})
        document = instance.post("/api/v1/documents", json={
            "mode": "provided_text", "documents": [{"text": "社区阅读会在周五举办。"}],
        })
    assert health.status_code == 200
    assert chat.status_code == 200 and chat.json()["sources"][0]["source_name"].startswith("演示资料")
    assert document.status_code == 200 and document.json()["snapshot_id"]
    cap = capabilities.json()
    assert cap["mode"] == "qwen" and cap["is_mock"] is False
    assert cap["asr_enabled"] is False and cap["tts_enabled"] is False
    error = cap["configuration_error"]
    assert error["code"] == "SPEECH_CONFIG_INVALID" and error["retryable"] is False
    assert field in error["message"] and "仍可使用文字" in error["message"]
    assert asr.status_code == 200
    assert asr.json() == {
        "text": None, "confidence": None, "is_mock": False,
        "error": {**error, "code": "ASR_NOT_CONFIGURED"},
    }
    assert tts.status_code == 503
    assert tts.json()["error"] == {**error, "code": "TTS_NOT_CONFIGURED"}
    assert not any(secret in capabilities.text + asr.text + tts.text + caplog.text
                   for secret in ("sensitive-canary", "credential-canary", "fixture-speech-key"))


def test_valid_qwen_environment_exposes_real_capabilities_without_startup_network(qwen_environment):
    with TestClient(create_app(Settings())) as instance:
        cap = instance.get("/api/v1/speech/capabilities").json()
        assert isinstance(instance.app.state.speech, QwenSpeechService)
    assert cap["mode"] == "qwen" and cap["is_mock"] is False
    assert cap["asr_enabled"] is True and cap["tts_enabled"] is True
    assert "configuration_error" not in cap


def test_mock_ignores_empty_qwen_credentials(qwen_environment, monkeypatch):
    monkeypatch.setenv("SPEECH_MODE", "mock")
    monkeypatch.setenv("SPEECH_API_KEY", "")
    monkeypatch.setenv("SPEECH_ASR_BASE_URL", "")
    with TestClient(create_app(Settings())) as instance:
        cap = instance.get("/api/v1/speech/capabilities").json()
        assert isinstance(instance.app.state.speech, MockSpeechService)
    assert cap["mode"] == "mock" and cap["is_mock"] is True
    assert cap["asr_enabled"] is False and cap["tts_enabled"] is False
    assert "configuration_error" not in cap


def test_dashscope_standard_key_and_workspace_supply_official_urls(qwen_environment, monkeypatch):
    monkeypatch.delenv("SPEECH_API_KEY")
    monkeypatch.delenv("SPEECH_ASR_BASE_URL")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "offline-workspace-key")
    monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "fixture-workspace")
    monkeypatch.setenv("SPEECH_ASR_PROTOCOL", "qwen3_compatible")
    monkeypatch.setenv("SPEECH_ASR_MODEL", "qwen3-asr-flash")
    config = SpeechSettings.from_env(load_dotenv=False)
    assert config.asr_endpoint_base == "https://fixture-workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
    assert config.tts_endpoint_base == "https://fixture-workspace.cn-beijing.maas.aliyuncs.com/api/v1"
    assert "offline-workspace-key" not in repr(config)


@pytest.mark.parametrize(("changes", "field"), [
    ({"speech_tts_sample_rate": 9999}, "SPEECH_TTS_SAMPLE_RATE"),
    ({"speech_asr_extra_parameters": {"format": "mp3"}}, "SPEECH_ASR_EXTRA_PARAMETERS"),
])
def test_qwen_rejects_unsupported_sample_rate_and_format_override(changes, field):
    with pytest.raises(ValidationError, match=field):
        speech_settings(**changes)


@pytest.mark.parametrize(("audio", "code"), [
    (pcm_wav(1.2), "ASR_AUDIO_TOO_LONG"),
    (WAV[:-10], "ASR_AUDIO_UNREADABLE"),
])
def test_invalid_or_excess_duration_pcm_spends_no_quota(audio, code):
    def unexpected(_):
        pytest.fail("Invalid audio attempted an upstream call")
    service = QwenSpeechService(speech_settings(speech_asr_max_seconds=1), httpx.MockTransport(unexpected))
    assert run(service.transcribe(asr_request(audio))).error.code == code
    assert service.provider_status["asr"] == "not_checked"


@pytest.mark.parametrize("target", [
    "https://127.0.0.1/secret", "https://cdn.example.org/audio.wav",
    "https://sample.oss-cn-beijing.aliyuncs.com.evil.example/audio.wav",
    "https://user@sample.oss-cn-beijing.aliyuncs.com/audio.wav",
])
def test_tts_checks_audio_destination_before_second_http_request(target):
    calls = []
    def handler(request):
        calls.append(request.method)
        return httpx.Response(200, json={"output": {"audio": {"url": target}}})

    service = QwenSpeechService(speech_settings(), httpx.MockTransport(handler))
    assert run(service.synthesize(TTSRequest(text="离线测试"))).error.code == "TTS_INVALID_RESPONSE"
    assert calls == ["POST"]


def test_tts_storage_uses_no_key_does_not_follow_redirects_and_hides_signed_url(caplog):
    caplog.set_level("INFO", logger="httpx")
    caplog.set_level("INFO", logger="uvicorn.error.speech")
    calls = []
    def handler(request):
        calls.append(request.method)
        if request.method == "POST":
            assert request.headers.get("Authorization")
            return httpx.Response(200, json={"output": {"audio": {
                "url": "https://sample.oss-cn-beijing.aliyuncs.com/clip.wav?signature=synthetic-secret"
            }}})
        assert "Authorization" not in request.headers
        return httpx.Response(302, headers={"Location": "https://127.0.0.1/fake-canary"})

    service = QwenSpeechService(speech_settings(), httpx.MockTransport(handler))
    assert run(service.synthesize(TTSRequest(text="不记录这段回答"))).error
    assert calls == ["POST", "GET"]
    assert "operation=tts_audio http_status=302" in caplog.text
    assert all(value not in caplog.text for value in ("synthetic-secret", "fake-canary", "不记录这段回答", "test-placeholder"))


@pytest.mark.parametrize("operation", ["asr", "tts"])
def test_wall_timeout_cancels_stream_closes_body_and_does_not_retry(operation, caplog):
    caplog.set_level("INFO", logger="uvicorn.error.speech")
    events = []
    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(20):
                await asyncio.sleep(.02)
                yield b"x"

        async def aclose(self):
            await asyncio.sleep(0)
            events.append("closed")

    async def handler(request):
        events.append(request.method)
        if operation == "tts" and request.method == "POST":
            await asyncio.sleep(.05)
            return httpx.Response(200, json={"output": {"audio": {
                "url": "https://sample.oss-cn-beijing.aliyuncs.com/clip.wav"
            }}})
        return httpx.Response(200, stream=SlowBody())

    service = QwenSpeechService(speech_settings(speech_timeout_seconds=.11), httpx.MockTransport(handler))
    if operation == "asr":
        result = run(service.transcribe(asr_request()))
        assert events == ["POST", "closed"]
    else:
        result = run(service.synthesize(TTSRequest(text="合成超时")))
        assert events == ["POST", "GET", "closed"]
    assert result.error.code == operation.upper() + "_TIMEOUT"
    assert service.provider_status[operation] == "error"
    assert "exception_type=CancelledError" in caplog.text and "retry_count=0" in caplog.text

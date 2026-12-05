import asyncio
import json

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

WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24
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
            return httpx.Response(200, json={"output": {"audio": {"url": "https://example-oss.test/a.wav"}}})
        return httpx.Response(200, content=WAV)

    service = QwenSpeechService(speech_settings(), httpx.MockTransport(handler))
    result = run(service.synthesize(TTSRequest(text="社区体检在卫生服务中心报名", speed=speed)))
    assert result.audio == WAV and result.media_type == "audio/wav" and result.error is None


def test_tts_instruction_is_opt_in_only():
    def handler(request):
        if request.url.path.endswith("/SpeechSynthesizer"):
            assert json.loads(request.content)["input"]["instruction"] == "请讲四川话。"
            return httpx.Response(200, json={"output": {"audio": {"url": "https://example-oss.test/a.wav"}}})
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
            return httpx.Response(200, json={"output": {"audio": {"url": "https://example-oss.test/a.wav"}}})
        return httpx.Response(200, content=downloaded)

    service = QwenSpeechService(speech_settings(), httpx.MockTransport(handler))
    assert run(service.synthesize(TTSRequest(text="文字回答"))).error.code == code


def test_tts_oversize_download_is_rejected():
    def handler(request):
        if request.url.path.endswith("/SpeechSynthesizer"):
            return httpx.Response(200, json={"output": {"audio": {"url": "https://example-oss.test/a.wav"}}})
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

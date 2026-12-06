import base64
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar

import anyio
import httpx

from app.integrations.speech.audio import describe_container, detect_media_type, wav_duration_seconds
from app.integrations.speech.base import ASRRequest, ASRResult, TTSRequest, TTSResult
from app.integrations.speech.settings import SpeechSettings
from app.schemas.common import ErrorDetail

# 文本上限与 Text 契约一致；超长不截断，宁可报错也不交出残缺转写。
_TEXT_LIMIT = 2000
_TTS_MIME = {"wav": "audio/wav", "mp3": "audio/mpeg"}
# 官方要求 parameters.format 填音频实际格式；取值取自百炼「非实时语音识别」音频规格表。
_ASR_FORMAT = {"audio/wav": "wav", "audio/mpeg": "mp3", "audio/webm": "webm"}


_JSON_LIMIT = 1024 * 1024
_OSS_HOST = re.compile(r"[^.]+\.oss-[a-z0-9-]+\.aliyuncs\.com")
_LOG = logging.getLogger("uvicorn.error.speech")
_downloading_signed_audio = ContextVar("downloading_signed_audio", default=False)


class _OmitSignedAudioURL(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _downloading_signed_audio.get()


logging.getLogger("httpx").addFilter(_OmitSignedAudioURL())


class _BodyTooLarge(ValueError):
    pass


def _error(code: str, message: str, retryable: bool = False) -> ErrorDetail:
    return ErrorDetail(code=code, message=message, retryable=retryable)


class QwenSpeechService:
    """阿里云百炼（Model Studio）Qwen 语音服务适配器。

    契约要求失败也必须给出结构化结果，因此本类不抛异常：所有失败都变成 ErrorDetail，
    由上层决定是否降级为文字输入。错误信息不携带上游响应正文，避免泄露密钥或用户语音内容。

    ASR 支持两种官方协议，由 SPEECH_ASR_PROTOCOL 选择，二者请求体结构不同，不能混用：
    - qwen_audio：Qwen-Audio-ASR 原生 HTTP API，POST /services/aigc/multimodal-generation/generation，
      parameters.format 必填，语种走 parameters.language_hints，支持 keep_dialect 与热词 vocabulary。
    - qwen3_compatible：Qwen3-ASR-Flash 的 OpenAI 兼容接口，POST /chat/completions，语种走 asr_options.language。
    """
    is_mock = False

    def __init__(self, settings: SpeechSettings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.transport = transport
        self.provider_status = {"asr": "not_checked", "tts": "not_checked"}

    def _client(self) -> httpx.AsyncClient:
        budget = self.settings.speech_timeout_seconds
        return httpx.AsyncClient(
            timeout=httpx.Timeout(budget, connect=min(5, budget), pool=min(5, budget)),
            transport=self.transport, follow_redirects=False,
        )

    @asynccontextmanager
    async def _turn_client(self):
        with anyio.fail_after(self.settings.speech_timeout_seconds):
            client = self._client()
            try:
                yield client
            finally:
                with anyio.CancelScope(shield=True):
                    await client.aclose()

    async def _read(self, client: httpx.AsyncClient, request: httpx.Request, operation: str, limit: int) -> bytes:
        started = time.monotonic()
        response = None
        failure = None
        data = bytearray()
        try:
            response = await client.send(request, stream=True)
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("Unexpected response status")
            declared = response.headers.get("content-length", "")
            if declared.isdecimal() and int(declared) > limit:
                raise _BodyTooLarge
            async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                if len(data) + len(chunk) > limit:
                    raise _BodyTooLarge
                data.extend(chunk)
            return bytes(data)
        except BaseException as exc:
            failure = type(exc).__name__
            raise
        finally:
            if response is not None:
                with anyio.CancelScope(shield=True):
                    await response.aclose()
            _LOG.info(
                "speech_provider provider=qwen operation=%s http_status=%s elapsed_ms=%.2f "
                "exception_type=%s response_received=%s response_bytes=%d retry_count=0",
                operation, response.status_code if response is not None else None,
                (time.monotonic() - started) * 1000, failure, response is not None, len(data),
            )

    @staticmethod
    def _audio_url(value: object) -> httpx.URL:
        if not isinstance(value, str):
            raise ValueError("Missing audio URL")
        url = httpx.URL(value)
        if (url.scheme != "https" or url.userinfo or url.port not in (443, None) or url.fragment
                or not (_OSS_HOST.fullmatch(url.host) or url.host.endswith(".alcasset.com"))):
            raise ValueError("Unexpected audio storage address")
        return url

    @property
    def _headers(self) -> dict:
        return {
            "Authorization": "Bearer " + self.settings.speech_api_key.get_secret_value(),
            "Content-Type": "application/json",
        }

    @staticmethod
    def _failure(prefix: str, exc: Exception) -> ErrorDetail:
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            return _error(prefix + "_TIMEOUT", "语音服务响应较慢，请稍后重试，或改用文字。", True)
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            if status in (401, 403):
                return _error(prefix + "_UNAUTHORIZED", "语音服务鉴权失败，请联系维护人员检查密钥配置。")
            if status == 429:
                return _error(prefix + "_RATE_LIMITED", "语音服务当前排队较多，请稍后重试。", True)
            if status >= 500:
                return _error(prefix + "_UNAVAILABLE", "语音服务暂时不可用，请改用文字输入。", True)
            return _error(prefix + "_REJECTED", "语音服务拒绝了这次请求，请联系维护人员检查音频格式与参数。")
        if isinstance(exc, (httpx.RequestError, ImportError)):
            return _error(prefix + "_UNAVAILABLE", "暂时无法连接语音服务，请改用文字输入。", True)
        return _error(prefix + "_INVALID_RESPONSE", "语音服务返回了无法识别的结果，请重试或改用文字。", True)

    def _asr_payload(self, request: ASRRequest, audio_format: str, hint: str | None) -> tuple[str, dict]:
        data_uri = f"data:{request.media_type};base64," + base64.b64encode(request.audio).decode("ascii")
        audio_content = [{"type": "input_audio", "input_audio": {"data": data_uri}}]
        extra = dict(self.settings.speech_asr_extra_parameters)
        if self.settings.speech_asr_protocol == "qwen3_compatible":
            # OpenAI 兼容接口：asr_options.language 只接受一个语种代码。
            options: dict = {k: v for k, v in extra.items()}
            if hint:
                options.setdefault("language", hint)
            body = {
                "model": self.settings.speech_asr_model,
                "messages": [{"role": "user", "content": audio_content}],
                "stream": False,
            }
            if options:
                body["asr_options"] = options
            return self.settings.asr_endpoint_base + "/chat/completions", body
        # 原生协议：parameters 必填，且 format 必须写音频实际格式。
        parameters: dict = {**extra, "format": audio_format}
        if hint:
            parameters.setdefault("language_hints", [hint])
        return (
            self.settings.asr_endpoint_base + "/services/aigc/multimodal-generation/generation",
            {
                "model": self.settings.speech_asr_model,
                "input": {"messages": [{"role": "user", "content": audio_content}]},
                "parameters": parameters,
            },
        )

    def _asr_text(self, payload: dict) -> str | None:
        if self.settings.speech_asr_protocol == "qwen3_compatible":
            choices = payload["choices"]
            if not isinstance(choices, list) or not choices:
                raise ValueError("Invalid choices")
            text = choices[0]["message"]["content"]
        else:
            output = payload["output"]
            if not isinstance(output, dict):
                raise ValueError("Invalid output")
            text = output.get("text")
        if text is not None and not isinstance(text, str):
            raise ValueError("Invalid text")
        return text

    async def transcribe(self, request: ASRRequest) -> ASRResult:
        if self.settings.speech_mode != "qwen":
            return ASRResult(error=_error("ASR_NOT_CONFIGURED", "语音识别尚未接入，请改用文字输入。"))
        if len(request.audio) > self.settings.speech_asr_max_bytes:
            limit = self.settings.speech_asr_max_bytes // (1024 * 1024)
            return ASRResult(error=_error("ASR_AUDIO_TOO_LARGE", f"录音超过 {limit} MB，请分段再说一次。"))
        detected = detect_media_type(request.audio)
        if detected is None:
            return ASRResult(error=_error("ASR_AUDIO_UNREADABLE", f"这段音频无法识别为 wav、mp3 或 webm（实际为 {describe_container(request.audio)}），请检查录音设置。"))
        if detected != request.media_type:
            # 只信内容不信声明：避免把 webm 当 wav 发给模型后得到难以定位的 400。
            return ASRResult(error=_error("ASR_MEDIA_MISMATCH", f"音频实际编码为 {detected}，与声明的 {request.media_type} 不一致，请检查上传参数。"))

        if detected == "audio/wav":
            duration = wav_duration_seconds(request.audio)
            if duration is None:
                return ASRResult(error=_error("ASR_AUDIO_UNREADABLE", "WAV 录音没有可识别的 PCM 音频，请重新录音。"))
            if duration > self.settings.speech_asr_max_seconds:
                return ASRResult(error=_error("ASR_AUDIO_TOO_LONG", "录音时间太长，请分段录音或使用文字。"))

        hint = request.language_hint or self.settings.speech_asr_language_hint
        url, body = self._asr_payload(request, _ASR_FORMAT[detected], hint)
        try:
            async with self._turn_client() as client:
                request_to_provider = client.build_request(
                    "POST", url, headers={**self._headers, "X-DashScope-SSE": "disable"}, json=body,
                )
                raw = await self._read(client, request_to_provider, "asr", _JSON_LIMIT)
                text = self._asr_text(json.loads(raw))
        except (TimeoutError, httpx.HTTPError, ImportError, ValueError, KeyError, IndexError, TypeError) as exc:
            # 统一降级为结构化错误，不向上层抛供应商异常，也不回显响应正文。
            self.provider_status["asr"] = "error"
            return ASRResult(error=self._failure("ASR", exc))
        self.provider_status["asr"] = "ok"
        text = (text or "").strip()
        if not text:
            return ASRResult(error=_error("ASR_NO_SPEECH", "没有听清说话内容，请靠近手机再说一遍，或改用文字输入。", True))
        if len(text) > _TEXT_LIMIT:
            return ASRResult(error=_error("ASR_TEXT_TOO_LONG", "这段话太长了，请分成几句再说一次。"))
        # 同步识别返回的结果中没有整句置信度字段，按契约填 None，不编造数值。
        return ASRResult(text=text, confidence=None)

    async def synthesize(self, request: TTSRequest) -> TTSResult:
        if self.settings.speech_mode != "qwen":
            return TTSResult(error=_error("TTS_NOT_CONFIGURED", "语音播放尚未接入，请阅读文字回答。"))
        audio_format = self.settings.speech_tts_format
        media_type = _TTS_MIME[audio_format]
        payload: dict = {
            "text": request.text,
            "voice": self.settings.speech_tts_voice,
            "format": audio_format,
            "sample_rate": self.settings.speech_tts_sample_rate,
            # Qwen-Audio-TTS 的 input.rate 是数值语速，取值 [0.5, 2.0]，与契约的 speed 同区间，直接透传。
            "rate": round(float(request.speed), 2),
        }
        if self.settings.speech_tts_instruction:
            # 可选的自然语言指令（方言、语气）。语速已由 rate 控制，这里不再叠加语速指令。
            payload["instruction"] = self.settings.speech_tts_instruction
        try:
            async with self._turn_client() as client:
                upstream = client.build_request(
                    "POST", self.settings.tts_endpoint_base + "/services/audio/tts/SpeechSynthesizer",
                    headers=self._headers, json={"model": self.settings.speech_tts_model, "input": payload},
                )
                raw = await self._read(client, upstream, "tts", _JSON_LIMIT)
                url = self._audio_url(json.loads(raw)["output"]["audio"]["url"])
                download = client.build_request("GET", url, headers={"Accept-Encoding": "identity"})
                token = _downloading_signed_audio.set(True)
                try:
                    audio = await self._read(client, download, "tts_audio", self.settings.speech_tts_max_bytes)
                except _BodyTooLarge:
                    self.provider_status["tts"] = "error"
                    return TTSResult(error=_error("TTS_AUDIO_TOO_LARGE", "合成语音过长，请分段播放。"))
                finally:
                    _downloading_signed_audio.reset(token)
        except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, ImportError, ValueError, KeyError, IndexError, TypeError) as exc:
            self.provider_status["tts"] = "error"
            return TTSResult(error=self._failure("TTS", exc))
        if not audio:
            self.provider_status["tts"] = "error"
            return TTSResult(error=_error("TTS_EMPTY_AUDIO", "语音合成没有返回可播放内容，请阅读文字回答。", True))
        if detect_media_type(audio) != media_type or (media_type == "audio/wav" and wav_duration_seconds(audio) is None):
            self.provider_status["tts"] = "error"
            # 下载到的内容必须真的是声明格式，否则前端会拿到一个播不出声的文件。
            return TTSResult(error=_error("TTS_AUDIO_UNREADABLE", "语音合成返回的音频格式无法播放，请阅读文字回答。", True))
        self.provider_status["tts"] = "ok"
        return TTSResult(audio=audio, media_type=media_type)

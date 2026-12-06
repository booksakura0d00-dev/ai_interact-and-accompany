from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import Response
from pydantic import ValidationError

from app.core.errors import AppError
from app.integrations.speech.audio import CONTRACT_MEDIA_TYPES, describe_container
from app.integrations.speech.base import ASRRequest, ASRResult, TTSRequest
from app.schemas.common import ErrorDetail, ErrorResponse

router = APIRouter(prefix="/api/v1/speech", responses={code: {"model": ErrorResponse} for code in (413, 415, 422, 500, 502, 503, 504)})
# 这些错误码代表“服务没准备好或暂时不可用”，统一给 503，前端可提示稍后重试或改用文字。
_RETRY_SUFFIXES = ("NOT_CONFIGURED", "UNAUTHORIZED", "UNAVAILABLE", "RATE_LIMITED", "TIMEOUT")


def _declared_media_type(form_value: str | None, upload: UploadFile) -> str:
    # 浏览器 MediaRecorder 的 content-type 形如 audio/webm;codecs=opus，需要去掉参数部分。
    raw = (form_value or upload.content_type or "").split(";")[0].strip().lower()
    if raw not in CONTRACT_MEDIA_TYPES:
        raise AppError(
            "ASR_MEDIA_UNSUPPORTED",
            "本版只接收 audio/wav、audio/mpeg 或 audio/webm 格式的录音，请检查录音设置。",
            415,
        )
    return raw


@router.post("/transcribe", response_model=ASRResult)
async def transcribe(
    request: Request,
    audio: UploadFile = File(..., description="录音文件，multipart 上传；不要把音频塞进聊天 JSON"),
    media_type: str | None = Form(default=None, description="可选，覆盖浏览器上报的 content-type"),
    language_hint: str | None = Form(default=None, max_length=50),
):
    """把录音转成文字并原样返回。

    这个接口只负责转写：结果必须先显示给用户确认或修改，再由前端调用 /api/v1/chat。
    接口内部不会调用对话编排，避免识别错误被直接当成用户意图执行。
    """
    settings = request.app.state.speech_settings
    limit = settings.effective_asr_max_bytes
    try:
        data = await audio.read(limit + 1)
    finally:
        await audio.close()
    if not data:
        raise AppError("ASR_AUDIO_EMPTY", "没有收到录音内容，请重新录一次。", 422)
    if len(data) > limit:
        raise AppError("ASR_AUDIO_TOO_LARGE", "录音文件太大，请分段再说一次。", 413)
    declared = _declared_media_type(media_type, audio)
    try:
        payload = ASRRequest(audio=data, media_type=declared, language_hint=language_hint or None)
    except ValidationError:
        raise AppError("ASR_AUDIO_INVALID", f"这段音频不符合接口要求（实际为 {describe_container(data)}），请检查录音设置。", 422) from None
    # 服务层失败返回结构化 error，HTTP 仍为 200：前端据此就地提示“改用文字”，不按网络异常处理。
    config_error = request.app.state.speech_configuration_error
    if config_error is not None:
        return ASRResult(error=ErrorDetail(code="ASR_NOT_CONFIGURED", message=config_error.message))
    return await request.app.state.speech.transcribe(payload)


@router.post(
    "/synthesize", response_class=Response,
    responses={200: {"content": {
        mime: {"schema": {"type": "string", "format": "binary"}} for mime in ("audio/wav", "audio/mpeg")
    }, "description": "合成音频二进制"}},
)
async def synthesize(payload: TTSRequest, request: Request):
    """把文字合成为可播放音频，直接返回二进制，不返回音频地址。

    speed 透传为供应商的数值语速 input.rate（0.5~2.0）。若还要在播放时再调，用前端 playbackRate。
    """
    config_error = request.app.state.speech_configuration_error
    if config_error is not None:
        raise AppError("TTS_NOT_CONFIGURED", config_error.message, 503)
    result = await request.app.state.speech.synthesize(payload)
    if result.error is not None:
        status = 503 if result.error.code.endswith(_RETRY_SUFFIXES) else 502
        raise AppError(result.error.code, result.error.message, status, result.error.retryable)
    return Response(
        content=result.audio,
        media_type=result.media_type,
        # 语音内容属于用户数据，禁止中间层缓存。
        headers={"Cache-Control": "no-store", "X-Speech-Is-Mock": str(result.is_mock).lower()},
    )


@router.get("/capabilities")
async def capabilities(request: Request):
    """供前端在启动时判断是否显示录音与朗读按钮，避免把未接入的能力画成可用。"""
    settings = request.app.state.speech_settings
    service = request.app.state.speech
    mode = request.app.state.speech_mode
    config_error = request.app.state.speech_configuration_error
    enabled = service is not None and mode == "qwen"
    result = {
        "mode": mode,
        "is_mock": service is not None and bool(getattr(service, "is_mock", True)),
        "asr_enabled": enabled,
        "tts_enabled": enabled,
        "accepted_media_types": list(CONTRACT_MEDIA_TYPES),
        "max_audio_bytes": settings.effective_asr_max_bytes,
        "max_recording_seconds": settings.speech_asr_max_seconds,
        "request_timeout_ms": round(settings.speech_timeout_seconds * 1000),
        # Startup validates configuration without sending a billable request.
        "provider_status": getattr(service, "provider_status", {"asr": "not_checked", "tts": "not_checked"}),
        "speed_range": [0.5, 2],
        # 真实模式下 speed 映射为供应商的数值语速参数；mock 模式不合成音频，无语速可言。
        "speed_is_approximate": False,
        "transcript_requires_user_confirmation": True,
    }
    if config_error is not None:
        result["configuration_error"] = config_error.model_dump()
    return result

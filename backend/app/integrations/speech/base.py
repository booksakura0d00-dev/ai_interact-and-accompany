from typing import Literal, Protocol
from pydantic import Field, model_validator
from app.schemas.common import Contract, ErrorDetail, Text


ASR_MAX_BYTES = 5 * 1024 * 1024


class ASRRequest(Contract):
    audio: bytes = Field(min_length=1, max_length=ASR_MAX_BYTES)
    media_type: Literal["audio/wav", "audio/mpeg", "audio/webm"]
    language_hint: str | None = Field(default=None, max_length=50)


class ASRResult(Contract):
    text: Text | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    is_mock: bool = False
    error: ErrorDetail | None = None

    @model_validator(mode="after")
    def one_outcome(self):
        if (self.text is None) == (self.error is None):
            raise ValueError("必须返回文本或错误之一")
        return self


class TTSRequest(Contract):
    text: Text
    speed: float = Field(default=1, ge=.5, le=2)


class TTSResult(Contract):
    audio: bytes | None = None
    media_type: Literal["audio/wav", "audio/mpeg", "audio/webm"] | None = None
    is_mock: bool = False
    error: ErrorDetail | None = None

    @model_validator(mode="after")
    def one_outcome(self):
        if (self.audio is None) == (self.error is None):
            raise ValueError("必须返回音频或错误之一")
        if self.audio is not None and (not self.audio or self.media_type is None):
            raise ValueError("音频输出需要内容与 MIME 类型")
        return self


class SpeechService(Protocol):
    async def transcribe(self, request: ASRRequest) -> ASRResult: ...
    async def synthesize(self, request: TTSRequest) -> TTSResult: ...

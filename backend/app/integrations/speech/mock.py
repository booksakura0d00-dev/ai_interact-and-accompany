from app.integrations.speech.base import ASRRequest, ASRResult, TTSRequest, TTSResult
from app.schemas.common import ErrorDetail


class MockSpeechService:
    """不伪造转写或可播放音频；可显式注入人工转写以测试下游。"""
    def __init__(self, transcript: str | None = None):
        self.transcript = transcript

    async def transcribe(self, request: ASRRequest) -> ASRResult:
        if self.transcript:
            return ASRResult(text=self.transcript, is_mock=True)
        return ASRResult(is_mock=True, error=ErrorDetail(code="ASR_NOT_CONFIGURED", message="语音识别尚未接入，请改用文字输入。"))

    async def synthesize(self, request: TTSRequest) -> TTSResult:
        return TTSResult(is_mock=True, error=ErrorDetail(code="TTS_NOT_CONFIGURED", message="语音播放尚未接入，请阅读文字回答。"))

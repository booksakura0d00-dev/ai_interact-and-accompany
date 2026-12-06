"""音频真实编码嗅探：只信字节内容，不信调用方声明的 MIME。"""

import io
import wave


CONTRACT_MEDIA_TYPES = ("audio/wav", "audio/mpeg", "audio/webm")
# 仅用于把识别出的其他容器写进错误提示，帮助 Person 4 定位录音格式问题。
_OTHER_CONTAINERS = {b"OggS": "ogg", b"fLaC": "flac", b"FORM": "aiff"}


def detect_media_type(audio: bytes) -> str | None:
    """返回契约允许的 MIME，无法确认时返回 None；不猜测、不放行未知内容。"""
    if len(audio) < 4:
        return None
    if audio[:4] == b"RIFF" and audio[8:12] == b"WAVE":
        return "audio/wav"
    if audio[:4] == b"\x1a\x45\xdf\xa3":
        # EBML 容器；浏览器 MediaRecorder 默认产出 audio/webm;codecs=opus。
        return "audio/webm"
    if audio[:3] == b"ID3":
        return "audio/mpeg"
    if audio[0] == 0xFF and (audio[1] & 0xE0) == 0xE0:
        return "audio/mpeg"
    if audio[4:12] == b"ftypM4A " or (audio[4:8] == b"ftyp" and audio[8:11] in (b"M4A", b"mp4", b"iso")):
        # m4a/mp4 容器：模型侧可能支持，但不在本版契约内，交由上层明确报错。
        return None
    return None


def wav_duration_seconds(audio: bytes) -> float | None:
    """Read the declared PCM duration without decoding or persisting samples."""
    try:
        with wave.open(io.BytesIO(audio), "rb") as stream:
            frames = stream.getnframes()
            if not frames or len(stream.readframes(frames)) != frames * stream.getnchannels() * stream.getsampwidth():
                return None
            return frames / stream.getframerate()
    except (EOFError, wave.Error):
        return None


def describe_container(audio: bytes) -> str:
    """给出可公开的容器描述，用于错误提示，不回显音频内容。"""
    if not audio:
        return "空文件"
    detected = detect_media_type(audio)
    if detected:
        return detected
    for magic, name in _OTHER_CONTAINERS.items():
        if audio[:4] == magic:
            return name
    if audio[4:8] == b"ftyp":
        return "mp4/m4a"
    return "未识别的二进制内容"

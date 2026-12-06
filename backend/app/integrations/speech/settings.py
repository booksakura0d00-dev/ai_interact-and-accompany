import json
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from app.integrations.speech.base import ASR_MAX_BYTES


class SpeechConfigurationError(ValueError):
    """Only contains a public mode and configuration guidance."""

    def __init__(self, requested_mode: object, reason: str):
        self.mode = requested_mode if requested_mode in ("qwen", "mock") else "unavailable"
        super().__init__(f"语音配置有误：{reason}。您仍可使用文字。")


QWEN_TTS_SAMPLE_RATES = frozenset({8000, 12000, 16000, 22050, 24000, 44100, 48000})


def _invalid_setting(reason: str) -> PydanticCustomError:
    return PydanticCustomError("speech_setting", "{reason}", {"reason": reason})


def _check_endpoint(url: str, name: str, suffix: str) -> None:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
        httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        raise _invalid_setting(f"{name} 地址格式无效") from None
    if (parts.scheme not in {"http", "https"} or not host or port == 0
            or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or any(c.isspace() for c in url)):
        raise _invalid_setting(f"{name} 必须是无凭证、查询参数或片段的 HTTP(S) 地址")
    if parts.scheme == "http" and host not in {"localhost", "127.0.0.1", "::1"}:
        raise _invalid_setting(f"{name} 指向远程服务时必须使用 HTTPS")
    if not parts.path.rstrip("/").endswith(suffix):
        raise _invalid_setting(f"{name} 必须以 {suffix} 结尾")


class SpeechSettings(BaseModel):
    """语音模块独立配置；与 Person 1 的 Settings 分开，避免改动核心配置契约。"""
    model_config = ConfigDict(hide_input_in_errors=True)
    # mock 为默认值：没有密钥时整条链路仍可跑通，只是明确返回未接入错误。
    speech_mode: Literal["mock", "qwen"] = "mock"
    speech_api_key: SecretStr = SecretStr("")
    # 百炼的工作空间域名形如 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1，不写死。
    speech_asr_base_url: str = ""
    # qwen_audio：Qwen-Audio-ASR 原生 HTTP API（base_url 以 /api/v1 结尾）。
    # qwen3_compatible：Qwen3-ASR-Flash 的 OpenAI 兼容接口（base_url 以 /compatible-mode/v1 结尾）。
    speech_asr_protocol: Literal["qwen_audio", "qwen3_compatible"] = "qwen_audio"
    speech_asr_model: str = "qwen-audio-3.1-asr-flash"
    speech_asr_language_hint: str | None = Field(default="zh", max_length=50)
    # 合并进请求：qwen_audio 协议合并进 parameters（keep_dialect、vocabulary、vocabulary_id 等），
    # qwen3_compatible 协议合并进 asr_options（language、enable_itn）。字段名按官方文档填，代码不编造。
    speech_asr_extra_parameters: dict = Field(default_factory=dict)
    speech_tts_base_url: str = ""
    speech_tts_model: str = "qwen-audio-3.1-tts-flash"
    speech_tts_voice: str = "longanhuan_v3.1"
    # 可选的自然语言指令（如「请讲四川话」）；语速由契约的 speed 映射到 input.rate，不写在指令里。
    speech_tts_instruction: str = ""
    speech_tts_format: Literal["wav", "mp3"] = "wav"
    speech_tts_sample_rate: int = Field(default=24000, ge=8000, le=48000)
    speech_timeout_seconds: float = Field(default=30, gt=0, le=180)
    # 契约上限 5 MiB；真实模型另有上限：qwen-audio-3.1-asr-flash 为 2 GB / 5 分钟，qwen3-asr-flash 为 10 MB / 5 分钟。
    speech_asr_max_bytes: int = Field(default=ASR_MAX_BYTES, ge=1024, le=10 * 1024 * 1024)
    speech_asr_max_seconds: int = Field(default=60, ge=1, le=300)
    speech_tts_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024)

    @model_validator(mode="after")
    def validate_provider(self):
        if self.speech_mode == "qwen":
            key = self.speech_api_key.get_secret_value()
            if not key or not key.isascii() or not key.isprintable() or any(c.isspace() for c in key):
                raise _invalid_setting("SPEECH_API_KEY 为空或格式无效")
            if self.speech_tts_sample_rate not in QWEN_TTS_SAMPLE_RATES:
                raise _invalid_setting("SPEECH_TTS_SAMPLE_RATE 必须是百炼支持的采样率")
            if "format" in self.speech_asr_extra_parameters and self.speech_asr_protocol == "qwen_audio":
                raise _invalid_setting("SPEECH_ASR_EXTRA_PARAMETERS 不应覆盖自动识别的 format")
            if not self.speech_asr_model.strip():
                raise _invalid_setting("SPEECH_ASR_MODEL 不能为空")
            if not self.speech_tts_model.strip() or not self.speech_tts_voice.strip():
                raise _invalid_setting("SPEECH_TTS_MODEL 和 SPEECH_TTS_VOICE 不能为空")
            compatible = self.speech_asr_protocol == "qwen3_compatible"
            suffix = "/compatible-mode/v1" if compatible else "/api/v1"
            _check_endpoint(self.speech_asr_base_url, "SPEECH_ASR_BASE_URL", suffix)
            if self.speech_tts_base_url:
                _check_endpoint(self.speech_tts_base_url, "SPEECH_TTS_BASE_URL", "/api/v1")
            elif compatible:
                raise _invalid_setting("SPEECH_ASR_PROTOCOL=qwen3_compatible 时必须配置 SPEECH_TTS_BASE_URL")
        return self

    @property
    def effective_asr_max_bytes(self) -> int:
        return min(self.speech_asr_max_bytes, ASR_MAX_BYTES)

    @property
    def tts_endpoint_base(self) -> str:
        # TTS 与 ASR 通常同域；留出单独配置的余地。
        return (self.speech_tts_base_url or self.speech_asr_base_url).rstrip("/")

    @property
    def asr_endpoint_base(self) -> str:
        return self.speech_asr_base_url.rstrip("/")

    @classmethod
    def from_env(cls, *, load_dotenv: bool = True):
        env_file = Path(__file__).resolve().parents[3] / ".env"
        values = dotenv_values(env_file, encoding="utf-8") if load_dotenv else {}
        values.update(os.environ)
        data = {name: values[name.upper()] for name in cls.model_fields if name.upper() in values}
        mode = data.get("speech_mode", "mock")
        if mode == "qwen":
            if not data.get("speech_api_key") and values.get("DASHSCOPE_API_KEY"):
                data["speech_api_key"] = values["DASHSCOPE_API_KEY"]
            workspace = values.get("DASHSCOPE_WORKSPACE_ID")
            if not data.get("speech_asr_base_url") and workspace:
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", workspace):
                    raise SpeechConfigurationError(mode, "DASHSCOPE_WORKSPACE_ID 格式无效")
                origin = f"https://{workspace}.cn-beijing.maas.aliyuncs.com"
                compatible = data.get("speech_asr_protocol") == "qwen3_compatible"
                data["speech_asr_base_url"] = origin + ("/compatible-mode/v1" if compatible else "/api/v1")
                if compatible and not data.get("speech_tts_base_url"):
                    data["speech_tts_base_url"] = origin + "/api/v1"
        if "speech_asr_extra_parameters" in data and isinstance(data["speech_asr_extra_parameters"], str):
            try:
                parsed = json.loads(data["speech_asr_extra_parameters"] or "{}")
            except (ValueError, TypeError):
                raise SpeechConfigurationError(mode, "SPEECH_ASR_EXTRA_PARAMETERS 必须为 JSON 对象") from None
            if not isinstance(parsed, dict):
                raise SpeechConfigurationError(mode, "SPEECH_ASR_EXTRA_PARAMETERS 必须为 JSON 对象")
            data["speech_asr_extra_parameters"] = parsed
        if data.get("speech_asr_language_hint") == "":
            data["speech_asr_language_hint"] = None
        try:
            return cls.model_validate(data)
        except ValidationError as exc:
            reasons = []
            for issue in exc.errors(include_input=False, include_context=False, include_url=False):
                field = issue["loc"][0] if issue["loc"] else None
                if issue["type"] == "speech_setting":
                    # This error type is emitted only with the fixed guidance above.
                    reasons.append(issue["msg"])
                elif field in cls.model_fields:
                    reasons.append(f"{field.upper()} 的值无效")
            raise SpeechConfigurationError(mode, "、".join(reasons) or "请检查 SPEECH_* 设置") from None

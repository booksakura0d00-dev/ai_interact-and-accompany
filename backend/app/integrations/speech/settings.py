import json
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator


def _check_endpoint(url: str, name: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError(f"{name} 必须是无凭证、查询参数或片段的 HTTP(S) 地址")
    if parts.scheme == "http" and parts.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError(f"{name} 指向远程服务时必须使用 HTTPS")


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
    speech_asr_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=10 * 1024 * 1024)
    speech_tts_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024)

    @model_validator(mode="after")
    def validate_provider(self):
        if self.speech_mode == "qwen":
            if not self.speech_api_key.get_secret_value() or not self.speech_asr_model.strip():
                raise ValueError("真实模式必须配置 SPEECH_API_KEY 和 SPEECH_ASR_MODEL")
            if not self.speech_asr_base_url.strip():
                raise ValueError("真实模式必须配置 SPEECH_ASR_BASE_URL")
            _check_endpoint(self.speech_asr_base_url, "SPEECH_ASR_BASE_URL")
            # 两种协议的请求体不兼容，地址填错会得到难以定位的 404/400，在启动时就拦住。
            compatible = "compatible-mode" in self.speech_asr_base_url
            if self.speech_asr_protocol == "qwen3_compatible" and not compatible:
                raise ValueError("SPEECH_ASR_PROTOCOL=qwen3_compatible 时 SPEECH_ASR_BASE_URL 必须是 /compatible-mode/v1 地址")
            if self.speech_asr_protocol == "qwen_audio" and compatible:
                raise ValueError("SPEECH_ASR_PROTOCOL=qwen_audio 时 SPEECH_ASR_BASE_URL 必须是 /api/v1 地址")
            if self.speech_tts_base_url.strip():
                _check_endpoint(self.speech_tts_base_url, "SPEECH_TTS_BASE_URL")
                if "compatible-mode" in self.speech_tts_base_url:
                    raise ValueError("SPEECH_TTS_BASE_URL 必须是 /api/v1 地址，语音合成不走 OpenAI 兼容接口")
            elif compatible:
                # TTS 只有原生接口，兼容模式地址不能被它复用。
                raise ValueError("SPEECH_ASR_PROTOCOL=qwen3_compatible 时必须单独配置 SPEECH_TTS_BASE_URL（/api/v1）")
        return self

    @property
    def tts_endpoint_base(self) -> str:
        # TTS 与 ASR 通常同域；留出单独配置的余地。
        return (self.speech_tts_base_url or self.speech_asr_base_url).rstrip("/")

    @property
    def asr_endpoint_base(self) -> str:
        return self.speech_asr_base_url.rstrip("/")

    @classmethod
    def from_env(cls):
        env_file = Path(__file__).resolve().parents[3] / ".env"
        values = {**dotenv_values(env_file, encoding="utf-8"), **os.environ}
        data = {name: values[name.upper()] for name in cls.model_fields if name.upper() in values}
        if "speech_asr_extra_parameters" in data and isinstance(data["speech_asr_extra_parameters"], str):
            try:
                parsed = json.loads(data["speech_asr_extra_parameters"] or "{}")
            except (ValueError, TypeError):
                raise ValueError("SPEECH_ASR_EXTRA_PARAMETERS 必须为 JSON 对象") from None
            if not isinstance(parsed, dict):
                raise ValueError("SPEECH_ASR_EXTRA_PARAMETERS 必须为 JSON 对象")
            data["speech_asr_extra_parameters"] = parsed
        if data.get("speech_asr_language_hint") == "":
            data["speech_asr_language_hint"] = None
        return cls.model_validate(data)

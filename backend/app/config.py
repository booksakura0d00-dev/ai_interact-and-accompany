import os
from math import ceil
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    llm_mode: Literal["mock", "openai_compatible"] = "mock"
    # Independent document provider; external mode only admits server-owned demo inputs.
    document_llm_mode: Literal["mock", "openai_compatible"] = "mock"
    llm_api_key: SecretStr = SecretStr("")
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = ""
    llm_timeout_seconds: float = Field(default=20, gt=0, le=120)
    llm_connect_timeout_seconds: float = Field(default=4, gt=0, le=120)
    llm_read_timeout_seconds: float | None = Field(default=None, gt=0, le=120)
    llm_write_timeout_seconds: float = Field(default=5, gt=0, le=120)
    llm_pool_timeout_seconds: float = Field(default=2, gt=0, le=120)
    chat_intent_timeout_seconds: float = Field(default=7, gt=0, le=120)
    chat_knowledge_timeout_seconds: float = Field(default=3, gt=0, le=120)
    chat_answer_timeout_seconds: float = Field(default=20, gt=0, le=120)
    chat_turn_timeout_seconds: float = Field(default=35, gt=0, le=180)
    chat_frontend_timeout_seconds: float = Field(default=45, gt=0, le=240)
    chat_idempotency_ttl_seconds: float = Field(default=300, gt=0, le=86400)
    chat_idempotency_max_entries: int = Field(default=512, ge=1, le=5000)
    llm_json_mode: bool = False
    # default 不发送供应商扩展字段，保持通用兼容性。
    llm_thinking: Literal["default", "disabled", "enabled"] = "default"
    llm_max_tokens: int | None = Field(default=None, ge=1, le=393216)
    intent_confidence_threshold: float = Field(default=.75, ge=0, le=1)
    session_ttl_seconds: int = Field(default=1800, ge=1)
    session_max_count: int = Field(default=500, ge=1)
    session_max_messages: int = Field(default=20, ge=2, le=100)
    integration_timeout_seconds: float = Field(default=25, gt=0, le=180)
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]

    @model_validator(mode="after")
    def validate_provider(self):
        if "openai_compatible" in (self.llm_mode, self.document_llm_mode):
            if not self.llm_api_key.get_secret_value() or not self.llm_model.strip():
                raise ValueError("真实模式必须配置 LLM_API_KEY 和 LLM_MODEL")
            from urllib.parse import urlsplit
            url = urlsplit(self.llm_base_url)
            if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError("LLM_BASE_URL 必须是无凭证、查询参数或片段的 HTTP(S) 地址")
            if url.scheme == "http" and url.hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError("远程模型服务必须使用 HTTPS")
        if ceil(self.chat_frontend_timeout_seconds * 1000) <= ceil(self.chat_turn_timeout_seconds * 1000):
            raise ValueError("CHAT_FRONTEND_TIMEOUT_SECONDS 必须大于 CHAT_TURN_TIMEOUT_SECONDS")
        if "*" in self.cors_origins:
            raise ValueError("CORS_ORIGINS 必须列出允许访问的前端地址")
        return self

    @classmethod
    def from_env(cls):
        import json
        env_file = Path(__file__).resolve().parents[1] / ".env"
        values = {**dotenv_values(env_file, encoding="utf-8"), **os.environ}
        data = {name: values[name.upper()] for name in cls.model_fields if name.upper() in values}
        if "cors_origins" in data:
            try:
                data["cors_origins"] = json.loads(data["cors_origins"])
            except (ValueError, TypeError):
                raise ValueError("CORS_ORIGINS 必须为 JSON 字符串数组") from None
        return cls.model_validate(data)

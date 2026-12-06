from contextlib import asynccontextmanager
import logging
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from app.api.routes import chat, documents, health, speech as speech_routes
from app.config import Settings
from app.core.chat_idempotency import ChatIdempotency
from app.core.dialogue import DialogueService
from app.core.document_service import DocumentService
from app.core.document_sources import DocumentKnowledgeService, MockDocumentKnowledgeService
from app.core.errors import AppError
from app.core.llm.base import LLMClient
from app.core.llm.mock import MockLLM
from app.core.llm.provider import OpenAICompatibleLLM
from app.integrations.knowledge import build_knowledge_service
from app.integrations.knowledge.base import KnowledgeService
from app.integrations.speech.base import SpeechService
from app.integrations.speech.mock import MockSpeechService
from app.integrations.speech.qwen import QwenSpeechService
from app.integrations.speech.settings import SpeechConfigurationError, SpeechSettings
from app.schemas.common import ErrorDetail, ErrorResponse


def create_app(
    settings: Settings | None = None,
    *,
    llm: LLMClient | None = None,
    knowledge: KnowledgeService | None = None,
    document_source: DocumentKnowledgeService | None = None,
    document_llm: LLMClient | None = None,
    speech: SpeechService | None = None,
    speech_settings: SpeechSettings | None = None,
) -> FastAPI:
    # Validate configuration before startup, without logging credentials or user data.
    config = settings or Settings.from_env()
    speech_error = None
    try:
        speech_config = speech_settings or SpeechSettings.from_env()
    except SpeechConfigurationError as exc:
        speech_error = exc
        speech_config = SpeechSettings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        provider = llm if llm is not None else (MockLLM() if config.llm_mode == "mock" else OpenAICompatibleLLM(config))
        app.state.settings = config
        app.state.chat_idempotency = ChatIdempotency(
            config.chat_idempotency_ttl_seconds, config.chat_idempotency_max_entries,
        )
        app.state.dialogue = DialogueService(
            config, provider, knowledge if knowledge is not None else build_knowledge_service(),
        )
        app.state.documents = DocumentService(
            config,
            app.state.dialogue.store,
            document_llm if document_llm is not None else (
                MockLLM() if config.document_llm_mode == "mock" else OpenAICompatibleLLM(config)
            ),
            document_source if document_source is not None else MockDocumentKnowledgeService(),
        )
        app.state.speech_settings = speech_config
        app.state.speech_mode = speech_error.mode if speech_error else speech_config.speech_mode
        app.state.speech_configuration_error = (
            ErrorDetail(code="SPEECH_CONFIG_INVALID", message=str(speech_error)) if speech_error else None
        )
        app.state.speech = None
        if speech_error is None:
            app.state.speech = speech if speech is not None else (
                MockSpeechService() if speech_config.speech_mode == "mock" else QwenSpeechService(speech_config)
            )
        try:
            yield
        finally:
            await app.state.dialogue.close()
            app.state.dialogue.store.sessions.clear()

    app = FastAPI(title="适老化信息助手", version="0.1.0", lifespan=lifespan)
    app.include_router(health.router)
    app.include_router(chat.router)
    app.include_router(documents.router)
    app.include_router(speech_routes.router)

    def error_response(code: str, message: str, status: int, retryable: bool = False):
        body = ErrorResponse(error=ErrorDetail(code=code, message=message, retryable=retryable))
        return JSONResponse(status_code=status, content=body.model_dump())

    @app.middleware("http")
    async def contain_unexpected_errors(request: Request, call_next):
        # 在异常到达 Uvicorn 前处理，避免服务器 traceback 输出上游正文。
        try:
            return await call_next(request)
        except Exception as exc:
            logging.getLogger("app").error("Unhandled application error type=%s", type(exc).__name__)
            return error_response("INTERNAL_ERROR", "服务遇到问题，请稍后重试。", 500, True)

    @app.exception_handler(AppError)
    async def application_error(request: Request, exc: AppError):
        return error_response(exc.code, exc.message, exc.status_code, exc.retryable)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # 不回显输入，避免错误正文包含用户隐私或误输入的密钥。
        return error_response("VALIDATION_ERROR", "请求格式不正确，请检查必填字段、文字长度和确认参数。", 422)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if exc.status_code == 405:
            message = "此接口不支持当前请求方法。聊天和确认需使用 POST，请打开 /docs 提交请求。"
        elif exc.status_code == 404:
            message = "没有找到这个地址。请打开 /docs 测试接口，或打开 /health 检查服务。"
        else:
            message = "请求地址或方法不可用，请打开 /docs 查看接口用法。"
        return error_response("HTTP_ERROR", message, exc.status_code)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception):
        logging.getLogger("app").error("Unhandled application error type=%s", type(exc).__name__)
        return error_response("INTERNAL_ERROR", "服务遇到问题，请稍后重试。", 500, True)

    # 最后注册，使 CORS 包住错误脱敏中间件，前端也能读取错误 JSON。
    app.add_middleware(
        CORSMiddleware, allow_origins=config.cors_origins, allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "Idempotency-Key"], expose_headers=["X-Speech-Is-Mock"],
    )
    return app


app = create_app()

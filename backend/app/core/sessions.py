from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic
from uuid import UUID, uuid4
from app.config import Settings
from app.core.errors import AppError
from app.schemas.chat import Message
from app.schemas.intent import IntentResult
from app.core.document_context import DocumentContext
from app.core.dialogue_guidance import GuidanceContext


@dataclass
class Session:
    id: UUID = field(default_factory=uuid4)
    history: list[Message] = field(default_factory=list)
    last_query: str | None = None
    pending: IntentResult | None = None
    confirmation_id: UUID | None = None
    turn: int = 0
    # 用户已接受话题，但仍须补充信息；此时重复点“是”不能完成任务。
    awaiting_details: bool = False
    replacements: list[tuple[str, str]] = field(default_factory=list)
    touched: float = field(default_factory=monotonic)
    busy: bool = False
    document_context: DocumentContext | None = None
    guidance: GuidanceContext | None = None


class SessionStore:
    """单进程、单事件循环的有界内存存储。不得以多个 Uvicorn worker 运行。"""
    def __init__(self, settings: Settings):
        self.settings = settings
        self.sessions: dict[UUID, Session] = {}

    def _expire(self):
        now = monotonic()
        for key, session in list(self.sessions.items()):
            if not session.busy and now - session.touched >= self.settings.session_ttl_seconds:
                del self.sessions[key]

    def read(self, session_id: UUID) -> Session:
        """Detached read, without TTL renewal or exposing mutable stored state."""
        import copy
        self._expire()
        session = self.sessions.get(session_id)
        if session is None:
            raise AppError("SESSION_NOT_FOUND", "对话已过期或不存在，请开始新对话。", 404)
        if session.busy:
            raise AppError("SESSION_BUSY", "上一条消息还在处理，请稍等。", 409, True)
        return copy.deepcopy(session)

    def _commit(self, draft: Session):
        """Single replacement, kept separate for commit fault-injection tests."""
        self.sessions[draft.id] = draft

    @contextmanager
    def transaction(self, session_id: UUID | None):
        import copy
        self._expire()
        created = session_id is None
        if created:
            if len(self.sessions) >= self.settings.session_max_count:
                raise AppError("SESSION_CAPACITY", "当前会话较多，请稍后再试。", 503, True)
            session = Session()
            self.sessions[session.id] = session
        else:
            session = self.sessions.get(session_id)
            if session is None:
                raise AppError("SESSION_NOT_FOUND", "对话已过期或不存在，请开始新对话。", 404)
        if session.busy:
            raise AppError("SESSION_BUSY", "上一条消息还在处理，请稍等。", 409, True)
        session.busy = True
        try:
            draft = copy.deepcopy(session)
            yield draft
            if draft.id != session.id:
                raise AppError("SESSION_STATE_INVALID", "会话标识不能改变。", 500)
            draft.history = draft.history[-self.settings.session_max_messages:]
            if draft.document_context is not None:
                draft.document_context.validate(session.id, self.settings.session_max_messages, session.document_context)
            elif session.document_context is not None:
                raise AppError("DOCUMENT_STATE_INVALID", "不能删除当前会话的资料上下文。", 409)
            draft.touched = monotonic()
            draft.busy = False
            self._commit(draft)
        except BaseException:
            if created:
                self.sessions.pop(session.id, None)
            else:
                # Also undo a commit hook that failed after replacing the entry.
                self.sessions[session.id] = session
            raise
        finally:
            session.busy = False

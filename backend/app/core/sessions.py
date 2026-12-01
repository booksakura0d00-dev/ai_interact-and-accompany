from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic
from uuid import UUID, uuid4
from app.config import Settings
from app.core.errors import AppError
from app.schemas.chat import Message
from app.schemas.intent import IntentResult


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


class SessionStore:
    """单进程、单事件循环的有界内存存储。不得以多个 Uvicorn worker 运行。"""
    def __init__(self, settings: Settings):
        self.settings = settings
        self.sessions: dict[UUID, Session] = {}

    @contextmanager
    def transaction(self, session_id: UUID | None):
        import copy
        now = monotonic()
        for key, session in list(self.sessions.items()):
            if not session.busy and now - session.touched >= self.settings.session_ttl_seconds:
                del self.sessions[key]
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
        draft = copy.deepcopy(session)
        try:
            yield draft
        except BaseException:
            if created:
                self.sessions.pop(session.id, None)
            raise
        else:
            draft.history = draft.history[-self.settings.session_max_messages:]
            draft.touched = monotonic()
            draft.busy = False
            self.sessions[session.id] = draft
        finally:
            session.busy = False

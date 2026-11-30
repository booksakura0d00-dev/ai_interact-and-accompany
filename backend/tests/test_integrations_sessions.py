import asyncio
import pytest
from app.config import Settings
from app.core.errors import AppError
from app.core.sessions import SessionStore
from app.integrations.knowledge.mock import MockKnowledgeService
from app.integrations.speech.base import ASRRequest, TTSRequest
from app.integrations.speech.mock import MockSpeechService
from app.schemas.chat import Message
from app.schemas.knowledge import KnowledgeQuery


def test_mock_contracts():
    result = asyncio.run(MockKnowledgeService().search(KnowledgeQuery(query="手机字体")))
    assert result.is_mock and result.results[0].url is None
    audio = ASRRequest(audio=b"synthetic-test", media_type="audio/wav")
    unavailable = asyncio.run(MockSpeechService().transcribe(audio))
    assert unavailable.error.code == "ASR_NOT_CONFIGURED"
    injected = asyncio.run(MockSpeechService("人工示例：手机字体").transcribe(audio))
    assert injected.is_mock and injected.confidence is None
    assert asyncio.run(MockSpeechService().synthesize(TTSRequest(text="示例"))).error.code == "TTS_NOT_CONFIGURED"


def test_session_capacity_expiry_and_busy():
    store = SessionStore(Settings(session_max_count=1))
    with store.transaction(None) as session:
        identifier = session.id
        with pytest.raises(AppError, match="上一条消息"):
            with store.transaction(identifier):
                pass
    with pytest.raises(AppError, match="会话较多"):
        with store.transaction(None):
            pass
    store.sessions[identifier].touched -= 2000
    with pytest.raises(AppError, match="已过期"):
        with store.transaction(identifier):
            pass
    with store.transaction(None):
        pass


def test_history_bound_and_transaction_rollback():
    store = SessionStore(Settings(session_max_messages=2))
    with store.transaction(None) as session:
        identifier = session.id
        session.history = [Message(role="user", content=str(i)) for i in range(5)]
    assert len(store.sessions[identifier].history) == 2
    with pytest.raises(RuntimeError):
        with store.transaction(identifier) as session:
            session.last_query = "uncommitted"
            raise RuntimeError()
    assert store.sessions[identifier].last_query is None

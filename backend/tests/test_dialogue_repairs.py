"""通过 DialogueService 真实事务检查状态，不调用外部模型。"""
import asyncio
from copy import deepcopy
import pytest
from app.config import Settings
from app.core.dialogue import DialogueService
from app.core.errors import AppError
from app.core.llm.mock import MockLLM
from app.schemas.chat import ChatRequest, ConfirmRequest
from app.schemas.intent import IntentResult
from app.schemas.knowledge import KnowledgeResult, Source


def intent(query="查询周六社区活动", *, category="information", confidence=.9, clarify=False, question=None):
    return IntentResult(category=category, summary="社区活动查询", query=query, confidence=confidence,
                        needs_confirmation=clarify, clarification_question=question)


class ScriptedLLM(MockLLM):
    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = []
        self.answers = []

    async def analyze(self, text, history, last_query):
        self.calls.append((text, deepcopy(history), last_query))
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step.model_copy(deep=True)

    async def answer(self, query, evidence):
        self.answers.append(query)
        return "人工测试资料"


class RecordingKnowledge:
    def __init__(self):
        self.queries = []

    async def search(self, request):
        self.queries.append(request.query)
        return KnowledgeResult(is_mock=True, results=[Source(title="人工样例", snippet="活动资料", source_name="测试", is_mock=True)])


def service(llm, **settings):
    return DialogueService(Settings(**settings), llm, RecordingKnowledge())


async def confirm(s, response, text=None, accepted=True):
    return await s.confirm(ConfirmRequest(session_id=response.session_id, confirmation_id=response.confirmation_id,
                                         confirmed=accepted if text is None else False, corrected_text=text))


@pytest.mark.parametrize("second", [
    intent(clarify=True, question="哪个社区？"),
    intent(confidence=.2),
    intent(query=None),
])
def test_confirm_respects_new_missing_information_and_confidence(second):
    async def run():
        llm = ScriptedLLM(intent(category="unclear", clarify=True, question="社区活动吗？"), second)
        s = service(llm)
        first = await s.chat(ChatRequest(text="活动那个"))
        result = await confirm(s, first)
        state = s.store.sessions[first.session_id]
        assert result.status == "needs_clarification" and not result.can_confirm
        assert state.awaiting_details and state.pending.needs_confirmation
        assert state.turn == 2 and state.confirmation_id != first.confirmation_id
        assert s.knowledge.queries == [] and llm.answers == []
        assert any(m.content == "是的" for m in llm.calls[-1][1])
        # 连续点击“是”不重复调用模型，也不跳过缺项。
        again = await confirm(s, result)
        assert again.status == "needs_clarification" and len(llm.calls) == 2
    asyncio.run(run())


def test_complete_confirm_enters_answer_and_clears_pending():
    async def run():
        s = service(ScriptedLLM(intent(category="unclear", clarify=True), intent()))
        first = await s.chat(ChatRequest(text="查询社区活动"))
        result = await confirm(s, first)
        state = s.store.sessions[first.session_id]
        assert result.status == "answered"
        assert state.pending is None and state.confirmation_id is None and not state.awaiting_details
        assert s.knowledge.queries == ["查询周六社区活动"]
    asyncio.run(run())


@pytest.mark.parametrize("correction", ["不是周六，是周日", "把周六改成周日", "改成周日"])
def test_local_correction_keeps_task_and_replaces_condition(correction):
    async def run():
        llm = ScriptedLLM(intent(clarify=True), intent("查询周日社区活动"))
        s = service(llm)
        first = await s.chat(ChatRequest(text="查询周六社区活动"))
        result = await confirm(s, first, correction)
        text, history, current = llm.calls[-1]
        assert "社区活动" in text and "周日" in text and "周六" not in text
        assert current == "查询周日社区活动" and history
        assert all("周六" not in m.content for m in history)
        state = s.store.sessions[first.session_id]
        assert any(m.content == correction for m in state.history)
        assert state.last_query == "查询周日社区活动"
        assert s.knowledge.queries == ["查询周日社区活动"] and result.status == "answered"
    asyncio.run(run())


@pytest.mark.parametrize("text", ["手机字体怎么调大", "不是社区活动，我想知道手机字体怎么调大"])
def test_new_request_replaces_task_context(text):
    async def run():
        llm = ScriptedLLM(intent(clarify=True), intent("手机字体怎么调大", category="knowledge"))
        s = service(llm)
        first = await s.chat(ChatRequest(text="查询周六社区活动"))
        result = await confirm(s, first, text)
        assert llm.calls[-1][1:] == ([], None)
        state = s.store.sessions[first.session_id]
        assert len(state.history) == 2 and state.history[0].content == text
        assert "社区" not in llm.calls[-1][0]
        assert state.last_query == "手机字体怎么调大" and not state.replacements
        assert result.session_id == first.session_id and result.turn == 2
    asyncio.run(run())


def test_two_followups_keep_latest_candidate_and_bounded_history():
    async def run():
        llm = ScriptedLLM(intent(category="unclear", clarify=True),
            intent(clarify=True, question="哪个社区？"),
            intent("查询周六朝阳社区活动", clarify=True, question="什么时段？"),
            intent("查询周六上午朝阳社区活动"))
        s = service(llm, session_max_messages=4)
        first = await s.chat(ChatRequest(text="查询周六社区活动"))
        second = await confirm(s, first)
        third = await s.chat(ChatRequest(text="朝阳社区", session_id=first.session_id))
        assert third.status == "needs_clarification" and not s.knowledge.queries
        assert s.store.sessions[first.session_id].last_query == "查询周六朝阳社区活动"
        assert len({first.confirmation_id, second.confirmation_id, third.confirmation_id}) == 3
        fourth = await confirm(s, third, "上午")
        assert fourth.status == "answered" and fourth.turn == 4
        assert s.knowledge.queries == ["查询周六上午朝阳社区活动"]
        assert all(len(call[1]) <= 4 for call in llm.calls)
        assert len(s.store.sessions[first.session_id].history) <= 4
    asyncio.run(run())


@pytest.mark.parametrize("corrected", [None, "不是周六，是周日"])
def test_followup_exception_rolls_back_all_session_state(corrected):
    async def run():
        llm = ScriptedLLM(intent(clarify=True), AppError("LLM_TIMEOUT", "超时", 504, True), intent("查询周日社区活动"))
        s = service(llm)
        first = await s.chat(ChatRequest(text="查询周六社区活动"))
        before = deepcopy(s.store.sessions[first.session_id])
        with pytest.raises(AppError):
            await confirm(s, first, corrected)
        assert s.store.sessions[first.session_id] == before
        assert not s.knowledge.queries
        assert (await confirm(s, first, corrected)).status == "answered"
    asyncio.run(run())


def test_rejected_condition_cannot_reappear_in_later_model_output():
    async def run():
        llm = ScriptedLLM(intent(clarify=True), intent("查询周日社区活动", clarify=True), intent("查询周六社区活动"))
        s = service(llm)
        first = await s.chat(ChatRequest(text="查询周六社区活动"))
        second = await confirm(s, first, "不是周六，是周日")
        third = await confirm(s, second)
        assert third.status == "needs_clarification" and not third.can_confirm
        assert "周六" not in s.store.sessions[first.session_id].pending.query
        assert not s.knowledge.queries
    asyncio.run(run())


def test_mock_local_correction_works_without_external_model():
    async def run():
        s = service(MockLLM())
        first = await s.chat(ChatRequest(text="查询周六社区活动"))
        pending = await s.chat(ChatRequest(text="那个", session_id=first.session_id))
        result = await confirm(s, pending, "不是周六，是周日")
        assert result.status == "answered" and result.intent.query == "查询周日社区活动"
        assert s.knowledge.queries[-1] == "查询周日社区活动"
    asyncio.run(run())


def test_location_replacement_and_same_task_question_keep_context():
    async def run():
        s = service(MockLLM())
        first = await s.chat(ChatRequest(text="查询朝阳社区活动"))
        pending = await s.chat(ChatRequest(text="那个", session_id=first.session_id))
        changed = await confirm(s, pending, "不是朝阳社区，是和平社区")
        assert "和平社区" in changed.intent.query and "朝阳" not in changed.intent.query
        followup = await s.chat(ChatRequest(text="社区活动几点开始", session_id=first.session_id))
        assert "和平社区" in followup.intent.query
    asyncio.run(run())


def test_unmatched_replacement_asks_without_searching_old_condition():
    async def run():
        s = service(MockLLM())
        first = await s.chat(ChatRequest(text="查询周六社区活动"))
        pending = await s.chat(ChatRequest(text="那个", session_id=first.session_id))
        count = len(s.knowledge.queries)
        result = await confirm(s, pending, "不是周五，是周日")
        assert result.status == "needs_clarification" and not result.can_confirm
        assert len(s.knowledge.queries) == count
    asyncio.run(run())


def test_ambiguous_local_change_does_not_become_new_task_or_conflicting_query():
    async def run():
        s = service(MockLLM())
        first = await s.chat(ChatRequest(text="查询周六朝阳社区活动"))
        pending = await s.chat(ChatRequest(text="那个", session_id=first.session_id))
        result = await confirm(s, pending, "我想改到和平社区")
        assert result.status == "needs_clarification" and not result.can_confirm
        assert len(s.knowledge.queries) == 1
        state = s.store.sessions[first.session_id]
        assert "周六朝阳社区活动" in state.last_query
        assert any(m.content == "查询周六朝阳社区活动" for m in state.history)
    asyncio.run(run())

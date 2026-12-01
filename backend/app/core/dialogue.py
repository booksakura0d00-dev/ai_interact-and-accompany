import asyncio
from uuid import uuid4
from app.config import Settings
from app.core.errors import AppError
from app.core.corrections import resolve_correction
from app.core.intent import IntentAnalyzer
from app.core.llm.base import LLMClient
from app.core.safety import SafetyPolicy
from app.core.sessions import Session, SessionStore
from app.integrations.knowledge.base import KnowledgeService
from app.schemas.chat import ChatRequest, ChatResponse, ConfirmRequest, Message
from app.schemas.intent import IntentCategory, IntentResult
from app.schemas.knowledge import KnowledgeQuery, KnowledgeResult


class DialogueService:
    def __init__(self, settings: Settings, llm: LLMClient, knowledge: KnowledgeService):
        self.settings, self.llm, self.knowledge = settings, llm, knowledge
        self.store = SessionStore(settings)
        self.analyzer = IntentAnalyzer(llm, settings.intent_confidence_threshold)
        self.safety = SafetyPolicy()

    def _response(self, session: Session, intent: IntentResult, message: str, *, evidence: KnowledgeResult | None = None, warnings: list[str] | None = None) -> ChatResponse:
        session.turn += 1
        session.history.append(Message(role="assistant", content=message))
        mock = self.llm.is_mock or bool(evidence and (evidence.is_mock or any(s.is_mock for s in evidence.results)))
        warning_list = list(warnings or [])
        if mock:
            warning_list.append("包含 Mock 模式或人工演示数据，不能视为真实模型能力或实时检索结果。")
        return ChatResponse(
            status="needs_clarification" if session.pending else "answered",
            session_id=session.id, turn=session.turn, message=message, intent=intent,
            confirmation_id=session.confirmation_id, can_confirm=bool(session.pending and session.pending.query and not session.awaiting_details),
            sources=evidence.results if evidence else [], warnings=warning_list, is_mock=mock,
        )

    def _clarify(self, session: Session, intent: IntentResult) -> ChatResponse:
        session.pending = intent
        if intent.query:
            session.last_query = intent.query
        session.confirmation_id = uuid4()
        return self._response(session, intent, intent.clarification_question or "请再补充一下您想问的事情。")

    def _safe_response(self, session: Session, message: str) -> ChatResponse:
        session.pending = None
        session.confirmation_id = None
        # 不把高风险问题留作后续模糊指代的候选。
        session.last_query = None
        session.awaiting_details = False
        session.replacements.clear()
        intent = IntentResult(category=IntentCategory.high_risk, summary="涉及健康、资金或其他高风险内容", confidence=1)
        return self._response(session, intent, message, warnings=["已启用高风险保护；未执行任何操作。"])

    async def _complete(self, session: Session, intent: IntentResult) -> ChatResponse:
        guard = self.safety.check((intent.query or "") + intent.summary)
        if guard or intent.category == IntentCategory.high_risk:
            return self._safe_response(session, guard or "这件事可能涉及较高风险，请先向相关专业人员核实。我不会代您执行操作。")
        session.pending = None
        session.confirmation_id = None
        session.awaiting_details = False
        session.last_query = intent.query
        if intent.category == IntentCategory.service:
            return self._response(session, intent, "我理解您想办理这件事。目前我可以帮助了解信息，但还不能代您预约、购买或办理。", warnings=["未执行任何外部操作。"])
        try:
            evidence = await asyncio.wait_for(self.knowledge.search(KnowledgeQuery(query=intent.query or intent.summary)), self.settings.integration_timeout_seconds)
            # 插件实现也要经过运行时校验。
            evidence = KnowledgeResult.model_validate(evidence)
        except asyncio.TimeoutError:
            raise AppError("KNOWLEDGE_TIMEOUT", "资料查询超时，请稍后重试。", 504, True) from None
        if not evidence.results:
            return self._response(session, intent, evidence.message or "没有找到可靠资料，请补充名称或换个问题。", evidence=evidence, warnings=["未找到资料，未生成事实性回答。"])
        answer = await self.llm.answer(intent.query or intent.summary, evidence)
        output_guard = self.safety.check(answer)
        if output_guard:
            return self._safe_response(session, output_guard)
        if evidence.is_mock or any(source.is_mock for source in evidence.results):
            answer = "【Mock 演示资料，非真实检索】\n" + answer
        elif self.llm.is_mock:
            answer = "【Mock 回答模式】\n" + answer
        return self._response(session, intent, answer, evidence=evidence)

    async def _process(self, session: Session, text: str) -> ChatResponse:
        guard = self.safety.check(text)
        if guard:
            return self._safe_response(session, guard)
        # 历史与当前查询都是上下文。当前用户文字单独传入，不重复放进 history。
        history = session.history[:-1][-self.settings.session_max_messages:]
        intent = await self.analyzer.analyze(text, history, session.last_query)
        return await self._apply_intent(session, intent)

    async def _apply_intent(self, session: Session, intent: IntentResult) -> ChatResponse:
        # 即使模型在后续轮次“记起”旧条件，也不能将其提交给检索。
        for old, new in session.replacements:
            if old in (intent.query or ""):
                intent.query = intent.query.replace(old, new)
                intent.needs_confirmation = True
                intent.clarification_question = "已保留您最新修改的条件，请再补充要查询的具体内容。"
                session.awaiting_details = True
        if intent.category == IntentCategory.high_risk or self.safety.check((intent.query or "") + intent.summary):
            return await self._complete(session, intent)
        if intent.needs_confirmation:
            return self._clarify(session, intent)
        return await self._complete(session, intent)

    async def chat(self, request: ChatRequest) -> ChatResponse:
        with self.store.transaction(request.session_id) as session:
            session.history.append(Message(role="user", content=request.text))
            short = request.text.strip(" 。！!，,.?")
            if session.pending and short in {"是", "是的", "对", "对的", "没错", "不是", "不对"}:
                return await self._confirm(session, short not in {"不是", "不对"}, None)
            if session.pending:
                return await self._correct(session, request.text)
            if session.last_query and resolve_correction(request.text, session.last_query).kind in {"new", "replace"}:
                return await self._correct(session, request.text)
            return await self._process(session, request.text)

    async def _correct(self, session: Session, text: str) -> ChatResponse:
        """先处理确定的替换；其余局部补充由模型结合有限历史理解。"""
        guard = self.safety.check(text)
        if guard:
            return self._safe_response(session, guard)
        correction = resolve_correction(text, session.last_query)
        session.awaiting_details = False
        if correction.kind == "reject":
            session.last_query = None
            session.replacements.clear()
            # 保留拒绝记录，但不再把被否认的任务作为当前模型上下文。
            session.history = [session.history[-1]]
            return self._clarify(session, IntentResult(category=IntentCategory.unclear,
                summary="原候选已被否认", confidence=0, needs_confirmation=True,
                clarification_question="好的，请告诉我您想了解的事情。"))
        if correction.kind == "unresolved":
            session.awaiting_details = True
            return self._clarify(session, IntentResult(category=IntentCategory.unclear,
                summary="尚未定位需要替换的条件", confidence=0, needs_confirmation=True,
                clarification_question="我还不能确定您要改哪一项，请把要查询的事情和修改后的条件一起说一下。"))
        if correction.kind == "new":
            session.last_query = None
            session.replacements.clear()
            session.history = [session.history[-1]]
            session.pending = None
            session.confirmation_id = None
            return await self._process(session, correction.text)
        elif correction.kind == "replace":
            session.last_query = correction.text
            # 只保留有界的当前任务修正，不建立无限历史。
            session.replacements = [(old, new) for old, new in session.replacements if old != correction.new]
            session.replacements.append((correction.old, correction.new))
            session.replacements = session.replacements[-self.settings.session_max_messages:]
            # 保留原始历史用于本会话回看，但送给模型的工作副本去掉已否定条件。
            history = [message.model_copy(update={"content": message.content.replace(correction.old, correction.new)})
                       for message in session.history[:-1][-self.settings.session_max_messages:]]
            intent = await self.analyzer.analyze(correction.text, history, correction.text)
            return await self._apply_intent(session, intent)
        session.pending = None
        session.confirmation_id = None
        return await self._process(session, text)

    async def _confirm(self, session: Session, confirmed: bool, corrected_text: str | None) -> ChatResponse:
        pending = session.pending
        if pending is None:
            raise AppError("NO_PENDING_CONFIRMATION", "目前没有需要确认的问题。", 409)
        if corrected_text:
            return await self._correct(session, corrected_text)
        if not confirmed or not pending.query:
            if not confirmed:
                session.last_query = None
                session.replacements.clear()
                session.history = [session.history[-1]]
            session.awaiting_details = True
            return self._clarify(session, IntentResult(category=IntentCategory.unclear, summary="等待用户补充需求", confidence=0,
                needs_confirmation=True, clarification_question="好的，请告诉我您具体想了解哪件事，可以只说几个关键词。"))
        if session.awaiting_details:
            # 不重复请求模型，不用连续“是的”代替缺少的信息。
            return self._clarify(session, pending)
        session.last_query = pending.query
        intent = await self.analyzer.analyze(pending.query,
            session.history[-self.settings.session_max_messages:], pending.query)
        if intent.needs_confirmation:
            session.awaiting_details = True
            intent.clarification_question = "我已记下您确认的意思。还需要您补充：" + (intent.clarification_question or "请说出具体条件。")[:1900]
        return await self._apply_intent(session, intent)

    async def confirm(self, request: ConfirmRequest) -> ChatResponse:
        with self.store.transaction(request.session_id) as session:
            if session.pending is None:
                raise AppError("NO_PENDING_CONFIRMATION", "目前没有需要确认的问题。", 409)
            if session.confirmation_id != request.confirmation_id:
                raise AppError("STALE_CONFIRMATION", "确认问题已经更新，请使用最新的问题。", 409)
            session.history.append(Message(role="user", content=request.corrected_text or ("是的" if request.confirmed else "不是")))
            return await self._confirm(session, request.confirmed, request.corrected_text)

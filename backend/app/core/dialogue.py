import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4
from app.config import Settings
from app.core.errors import AppError
from app.core.chat_lifecycle import TurnBudget, active_stage, correlation_id
from app.core.corrections import resolve_correction
from app.core.dialogue_guidance import GuidanceContext, device_name, guidance_request
from app.core.intent import IntentAnalyzer
from app.core.llm.base import LLMClient
from app.core.partial_answer import render_partial_answer, selectable_excerpts
from app.core.safety import SafetyPolicy
from app.core.sessions import Session, SessionStore
from app.integrations.knowledge.base import KnowledgeService
from app.schemas.chat import ChatRequest, ChatResponse, ConfirmRequest, Message
from app.schemas.intent import IntentCategory, IntentResult
from app.schemas.knowledge import KnowledgeQuery, KnowledgeResult


_budget: ContextVar[TurnBudget] = ContextVar("dialogue_budget")


class DialogueService:
    def __init__(self, settings: Settings, llm: LLMClient, knowledge: KnowledgeService):
        self.settings, self.llm, self.knowledge = settings, llm, knowledge
        self.store = SessionStore(settings)
        self.analyzer = IntentAnalyzer(llm, settings.intent_confidence_threshold)
        self.safety = SafetyPolicy()
        self._stage_tasks: set[asyncio.Task] = set()
        model = "mock" if llm.is_mock else settings.llm_model
        secret = settings.llm_api_key.get_secret_value()
        self.log_model = "unknown" if secret and secret in model else model

    @contextmanager
    def _turn(self, session_id):
        budget = TurnBudget(self.settings.chat_turn_timeout_seconds, self.log_model, self._stage_tasks)
        token = _budget.set(budget)
        correlation_token = correlation_id.set(correlation_id.get() or str(uuid4()))
        try:
            with self.store.transaction(session_id) as session:
                yield session
                budget.check()
        finally:
            _budget.reset(token)
            correlation_id.reset(correlation_token)

    async def close(self):
        # Completed handlers already requested cancellation of their pending stage tasks.
        if self._stage_tasks:
            await asyncio.wait(self._stage_tasks.copy(), timeout=0.5)

    async def _analyze(self, text, history, last_query):
        return await _budget.get().run("intent", self.settings.chat_intent_timeout_seconds,
                                       lambda: self.analyzer.analyze(text, history, last_query))

    async def _retrieve(self, query: KnowledgeQuery) -> KnowledgeResult:
        trace = active_stage.get()
        trace.request_bytes = len(query.model_dump_json().encode("utf-8"))
        try:
            result = await self.knowledge.search(query)
        except asyncio.TimeoutError:
            raise AppError("KNOWLEDGE_TIMEOUT", "资料查询超时，请稍后重试。", 504, True) from None
        trace.response_received = True
        # 插件实现也要经过运行时校验。
        evidence = KnowledgeResult.model_validate(result)
        trace.response_bytes = len(evidence.model_dump_json().encode("utf-8"))
        return evidence

    def _response(
        self, session: Session, intent: IntentResult, message: str, *,
        evidence: KnowledgeResult | None = None, warnings: list[str] | None = None,
        answer_generated: bool = False, reused_evidence: bool = False,
    ) -> ChatResponse:
        session.turn += 1
        session.history.append(Message(role="assistant", content=message))
        knowledge_mock = bool(evidence and (evidence.is_mock or any(source.is_mock for source in evidence.results)))
        warning_list = list(warnings or [])
        if self.llm.is_mock:
            model_note = "对话模型使用 Mock 模式。"
            if answer_generated:
                model_note += "本条回答由模拟模型生成。"
            else:
                model_note += "本轮未调用回答模型。"
            if evidence and evidence.provider_kind == "zhihu":
                if reused_evidence:
                    model_note += "本轮沿用此前的知乎站内资料。"
                else:
                    model_note += "资料来自知乎站内检索缓存。" if evidence.cache_hit else "本轮资料查询使用知乎站内检索。"
            warning_list.append(model_note)
        if knowledge_mock:
            warning_list.append("知识检索使用 Mock 资料，仅供演示。")
        return ChatResponse(
            status="needs_clarification" if session.pending else "answered",
            session_id=session.id, turn=session.turn, message=message, intent=intent,
            confirmation_id=session.confirmation_id, can_confirm=bool(session.pending and session.pending.query and not session.awaiting_details),
            sources=evidence.results if evidence else [], warnings=warning_list,
            is_mock=self.llm.is_mock or knowledge_mock,
        )

    def _clarify(self, session: Session, intent: IntentResult) -> ChatResponse:
        session.guidance = None
        session.pending = intent
        if intent.query:
            session.last_query = intent.query
        session.confirmation_id = uuid4()
        return self._response(session, intent, intent.clarification_question or "请再补充一下您想问的事情。")

    def _safe_response(self, session: Session, message: str) -> ChatResponse:
        session.guidance = None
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
            session.guidance = None
            return self._response(session, intent, "我理解您想办理这件事。目前我可以帮助了解信息，但还不能代您预约、购买或办理。", warnings=["未执行任何外部操作。"])
        query = KnowledgeQuery(query=intent.query or intent.summary)
        budget = _budget.get()
        knowledge_timeout = min(self.settings.chat_knowledge_timeout_seconds, self.settings.integration_timeout_seconds)
        evidence = await budget.run("knowledge", knowledge_timeout, lambda: self._retrieve(query))
        device = device_name(intent.query or "") or device_name(session.history[-1].content)
        context = GuidanceContext(intent, evidence, device)
        if context.only_other_devices():
            evidence = KnowledgeResult(is_mock=evidence.is_mock, provider_kind=evidence.provider_kind, cache_hit=evidence.cache_hit)
            context = GuidanceContext(intent, evidence, device)
        session.guidance = context
        if not evidence.results:
            message = context.first_question() or evidence.message or "没有找到可靠资料，请补充名称或换个问题。"
            return self._response(session, intent, message, evidence=evidence, warnings=["未找到资料，未生成事实性回答。"])
        warnings = [evidence.message] if evidence.message else []
        curated_guide = evidence.provider_kind == "curated" and bool(evidence.partial_excerpts)
        answer_generated = not evidence.missing_topics and not curated_guide
        if answer_generated:
            answer = await budget.run("answer", self.settings.chat_answer_timeout_seconds,
                                      lambda: self.llm.answer(query.query, evidence))
        else:
            answer = await self._partial_answer(query.query, evidence, budget, warnings)
        output_guard = self.safety.check(answer)
        if output_guard:
            return self._safe_response(session, output_guard)
        if evidence.is_mock or any(source.is_mock for source in evidence.results):
            answer = "【Mock 演示资料，非真实检索】\n" + answer
        elif self.llm.is_mock and answer_generated:
            answer = "【Mock 回答模式】\n" + answer
        return self._response(
            session, intent, answer, evidence=evidence, warnings=warnings, answer_generated=answer_generated,
        )

    async def _partial_answer(
        self, query: str, evidence: KnowledgeResult, budget: TurnBudget, warnings: list[str],
    ) -> str:
        if self.llm.is_mock and evidence.provider_kind != "curated":
            text = "\n\n".join(f"来源 {i}：{source.snippet}" for i, source in enumerate(evidence.results, 1))
            return f"目前只找到部分相关资料。{evidence.message or ''}\n\n{text}"
        excerpts = selectable_excerpts(evidence)
        order_answer = getattr(self.llm, "order_partial_answer", None)
        if (excerpts and order_answer is not None and evidence.provider_kind in {"zhihu", "curated"}
                and not self.llm.is_mock and not evidence.is_mock and not any(source.is_mock for source in evidence.results)):
            try:
                order = await budget.run("answer", self.settings.chat_answer_timeout_seconds,
                                         lambda: order_answer(query, evidence, excerpts))
                excerpts = [excerpts[index - 1] for index in order]
            except AppError as error:
                if error.code != "CHAT_ANSWER_TIMEOUT" and not error.code.startswith("LLM_"):
                    raise
                warnings.append("回答整理暂不可用，以下为已有来源摘录。")
        return render_partial_answer(evidence, excerpts)

    async def _process(self, session: Session, text: str) -> ChatResponse:
        guard = self.safety.check(text)
        if guard:
            return self._safe_response(session, guard)
        # 历史与当前查询都是上下文。当前用户文字单独传入，不重复放进 history。
        history = session.history[:-1][-self.settings.session_max_messages:]
        intent = await self._analyze(text, history, session.last_query)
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
        with self._turn(request.session_id) as session:
            session.history.append(Message(role="user", content=request.text))
            short = request.text.strip(" 。！!，,.?")
            if session.pending and short in {"是", "是的", "对", "对的", "没错", "不是", "不对"}:
                return await self._confirm(session, short not in {"不是", "不对"}, None)
            if session.pending:
                return await self._correct(session, request.text)
            context = session.guidance
            if context and session.last_query and context.intent.query == session.last_query:
                follow_up = guidance_request(request.text)
                if follow_up:
                    guard = self.safety.check(request.text)
                    if guard:
                        return self._safe_response(session, guard)
                    message, evidence = context.next_message(follow_up)
                    guard = self.safety.check(message)
                    if guard:
                        return self._safe_response(session, guard)
                    return self._response(
                        session, context.intent, message, evidence=evidence,
                        warnings=["沿用此前的来源。"] if evidence else None, reused_evidence=True,
                    )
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
            intent = await self._analyze(correction.text, history, correction.text)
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
        intent = await self._analyze(pending.query,
            session.history[-self.settings.session_max_messages:], pending.query)
        if intent.needs_confirmation:
            session.awaiting_details = True
            intent.clarification_question = "我已记下您确认的意思。还需要您补充：" + (intent.clarification_question or "请说出具体条件。")[:1900]
        return await self._apply_intent(session, intent)

    async def confirm(self, request: ConfirmRequest) -> ChatResponse:
        with self._turn(request.session_id) as session:
            if session.pending is None:
                raise AppError("NO_PENDING_CONFIRMATION", "目前没有需要确认的问题。", 409)
            if session.confirmation_id != request.confirmation_id:
                raise AppError("STALE_CONFIRMATION", "确认问题已经更新，请使用最新的问题。", 409)
            session.history.append(Message(role="user", content=request.corrected_text or ("是的" if request.confirmed else "不是")))
            return await self._confirm(session, request.confirmed, request.corrected_text)

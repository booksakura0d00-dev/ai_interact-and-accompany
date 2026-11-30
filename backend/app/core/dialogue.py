import asyncio
from uuid import uuid4
from app.config import Settings
from app.core.errors import AppError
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
            confirmation_id=session.confirmation_id, can_confirm=bool(session.pending and session.pending.query),
            sources=evidence.results if evidence else [], warnings=warning_list, is_mock=mock,
        )

    def _clarify(self, session: Session, intent: IntentResult) -> ChatResponse:
        session.pending = intent
        session.confirmation_id = uuid4()
        return self._response(session, intent, intent.clarification_question or "请再补充一下您想问的事情。")

    def _safe_response(self, session: Session, message: str) -> ChatResponse:
        session.pending = None
        session.confirmation_id = None
        # 不把高风险问题留作后续模糊指代的候选。
        session.last_query = None
        intent = IntentResult(category=IntentCategory.high_risk, summary="涉及健康、资金或其他高风险内容", confidence=1)
        return self._response(session, intent, message, warnings=["已启用高风险保护；未执行任何操作。"])

    async def _complete(self, session: Session, intent: IntentResult) -> ChatResponse:
        guard = self.safety.check((intent.query or "") + intent.summary)
        if guard or intent.category == IntentCategory.high_risk:
            return self._safe_response(session, guard or "这件事可能涉及较高风险，请先向相关专业人员核实。我不会代您执行操作。")
        session.pending = None
        session.confirmation_id = None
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
        intent = await self.analyzer.analyze(text, session.history[:-1], session.last_query)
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
            return await self._process(session, request.text)

    async def _confirm(self, session: Session, confirmed: bool, corrected_text: str | None) -> ChatResponse:
        pending = session.pending
        if pending is None:
            raise AppError("NO_PENDING_CONFIRMATION", "目前没有需要确认的问题。", 409)
        if corrected_text:
            # 用户更正取代旧候选，不能在含糊更正时再次猜回已被否认的对象。
            session.pending = None
            session.confirmation_id = None
            session.last_query = None
            session.history = [session.history[-1]]
            return await self._process(session, corrected_text)
        if not confirmed or not pending.query:
            session.last_query = None
            return self._clarify(session, IntentResult(category=IntentCategory.unclear, summary="等待用户补充需求", confidence=0,
                needs_confirmation=True, clarification_question="好的，请告诉我您具体想了解哪件事，可以只说几个关键词。"))
        # 已有类别时确认直接接受候选；不能因模型置信度不变而无限追问。
        intent = pending.model_copy(deep=True)
        if intent.category == IntentCategory.unclear:
            intent = await self.analyzer.analyze(pending.query, [], None)
        if intent.category == IntentCategory.unclear or intent.query is None:
            return self._clarify(session, intent)
        intent.needs_confirmation = False
        intent.clarification_question = None
        return await self._complete(session, intent)

    async def confirm(self, request: ConfirmRequest) -> ChatResponse:
        with self.store.transaction(request.session_id) as session:
            if session.pending is None:
                raise AppError("NO_PENDING_CONFIRMATION", "目前没有需要确认的问题。", 409)
            if session.confirmation_id != request.confirmation_id:
                raise AppError("STALE_CONFIRMATION", "确认问题已经更新，请使用最新的问题。", 409)
            session.history.append(Message(role="user", content=request.corrected_text or ("是的" if request.confirmed else "不是")))
            return await self._confirm(session, request.confirmed, request.corrected_text)

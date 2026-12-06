"""Stateless information understanding over immutable, explicitly selected snapshots."""
from collections import defaultdict
from datetime import datetime, timezone
from uuid import uuid4
from pydantic import ValidationError
from app.core.errors import AppError
from app.core.document_processing import locate_evidence, display, validate_result, invalid_evidence
from app.core.document_rules import literal_support, field_values, requested_fields, event_code, plain_explanation, LABELS
from app.schemas.document import (
    SnapshotView, DocumentRef, ExtractedFact, FactAlternative, FactState, Subject,
    UnderstandingResult, UnderstandingIssue, GroundedText, ActionItem, GenerationProvenance,
)
from app.schemas.document_candidates import DocumentModelRequest, ModelDocument, DocumentCandidates, ModelHistory


class InformationUnderstandingService:
    """No SessionStore ownership and no implicit search, refresh, fallback or side effects."""

    def __init__(self, llm):
        self.llm = llm

    async def understand(self, view: SnapshotView, *, selected_documents: tuple[DocumentRef, ...],
                         operation="summarize", question=None, history=(), synthetic_input=False) -> UnderstandingResult:
        try:
            view = SnapshotView.model_validate(view.model_dump())
            selected = tuple(DocumentRef.model_validate(r.model_dump()) for r in selected_documents)
            if not selected or len(selected) != len(set(selected)) or not set(selected) <= set(view.snapshot.document_refs):
                raise invalid_evidence()
            docs = tuple(next(d for d in view.documents if d.ref == ref) for ref in selected)
            # Internal UUIDs, source verification and upstream URLs never enter model output authority.
            aliases = {f"d{i}": d for i, d in enumerate(docs)}
            request = DocumentModelRequest(documents=tuple(ModelDocument(key=k, title=d.title, raw_text=d.raw_text,
                        paragraphs=d.paragraphs, completeness=d.completeness, is_mock=d.source.is_mock) for k, d in aliases.items()),
                        operation=operation, question=question, history=tuple(ModelHistory.model_validate(h) for h in history),
                        synthetic_input=synthetic_input)
        except ValidationError:
            raise AppError("DOCUMENT_INPUT_INVALID", "资料或理解请求格式不正确。", 422) from None
        # Keep the real-user gate here as well as in the concrete external provider.
        if not self.llm.is_mock and (not request.synthetic_input or any(not d.source.is_mock for d in docs)):
            raise AppError("DOCUMENT_REAL_DATA_DISABLED", "本批资料理解仅允许明确标记的模拟输入；真实资料尚未开放外发。", 422)
        raw = await self.llm.understand_document(request)
        try:
            candidates = DocumentCandidates.model_validate(raw.model_dump() if isinstance(raw, DocumentCandidates) else raw)
            return self._assemble(view, selected, aliases, request, candidates)
        except ValidationError:
            raise AppError("LLM_INVALID_RESPONSE", "资料理解输出未通过结构校验。", 502, True) from None

    def _assemble(self, view, selected, aliases, request, candidates):
        wanted = requested_fields(request.question, request.operation)
        subjects = []
        for s in candidates.subjects:
            if any(k not in aliases for k in s.document_keys):
                raise invalid_evidence()
            scope = tuple(aliases[k] for k in s.document_keys)
            codes = {event_code(d.raw_text) for d in scope}
            if len(scope) > 1 and len({d.document_id for d in scope}) > 1 and (None in codes or len(codes) != 1):
                raise AppError("DOCUMENT_SUBJECT_UNCERTAIN", "多份资料是否属于同一活动尚不明确，请分别选择资料。", 422)
            subjects.append(Subject(subject_id=s.key, label=scope[0].title, document_refs=tuple(d.ref for d in scope)))
        if {r for s in subjects for r in s.document_refs} != set(selected):
            raise invalid_evidence()
        evidence_by_span, preliminary = {}, []
        unsafe_source_requirement = False
        for candidate in candidates.facts:
            scope = tuple(aliases[k] for k in candidate.document_keys)
            state, value = candidate.state, candidate.value
            reason = None if state == FactState.supported else "现有提取结果尚不能确定这一项，请核实原文。"
            evidence = []
            for citation in candidate.citations:
                e = locate_evidence(aliases[citation.document_key], citation.paragraph_id, citation.quote, citation.start_char)
                key = (e.document_ref, e.paragraph_id, e.start_char, e.end_char)
                evidence.append(evidence_by_span.setdefault(key, e))
            if state == FactState.supported and not literal_support(candidate.category, value, evidence, scope):
                state, value, reason = FactState.unknown, None, "引用可以定位，但尚不能确定它支持这一解释。"
            if state == FactState.supported and candidate.category == "requirement" and any(
                w in value for w in ("停药", "加量", "剂量", "转账", "汇款", "验证码", "密码")
            ):
                unsafe_source_requirement = True
                state, value, reason = FactState.unknown, None, "这项要求涉及个人健康或账户操作，不能据通知作出决定。"
            if state == FactState.missing:
                present = any(c == candidate.category for d in scope for c, _, _ in field_values(d))
                if present or any(d.completeness != "full" for d in scope):
                    state, reason = FactState.unknown, "资料范围或缺项判断尚不充分，不能认定原文未提供。"
                else:
                    reason = "仅在已读取且声明完整的这些资料中未找到这一项。"
            preliminary.append((candidate.key, ExtractedFact(fact_id=uuid4(), subject_id=candidate.subject_key,
                category=candidate.category, label=LABELS[candidate.category], state=state, value=value,
                evidence_ids=tuple(dict.fromkeys(e.evidence_id for e in evidence)),
                scope_document_refs=tuple(d.ref for d in scope), alternatives=(), reason=reason)))
        # Explicit verified revisions may supersede only named fields, never based on publication recency.
        def superseded(fact):
            for doc in aliases.values():
                for revision in doc.revision_relations:
                    accepted = revision.status == "verified" or (doc.source.is_mock and revision.status == "mock_only")
                    if accepted and revision.replaces in fact.scope_document_refs and ("*" in revision.fields or fact.category in revision.fields):
                        # Require a supported replacement for this field before suppressing the old one.
                        if any(f.state == FactState.supported and f.category == fact.category and doc.ref in f.scope_document_refs for _, f in preliminary):
                            return True
            return False
        groups = defaultdict(list)
        for key, fact in preliminary:
            if not superseded(fact):
                groups[(fact.subject_id, fact.category)].append((key, fact))
        facts, key_to_fact = [], {}
        for entries in groups.values():
            supported = [(k, f) for k, f in entries if f.state == FactState.supported]
            values = {f.value for _, f in supported}
            scalar = entries[0][1].category in {"event_date", "event_time", "publication_date",
                "registration_start", "registration_deadline", "location"}
            if len(values) > 1 and scalar:
                # Literal conflicting candidates; no majority vote or model confidence.
                alternatives = []
                for value in sorted(values):
                    ids = tuple(dict.fromkeys(e for _, f in supported if f.value == value for e in f.evidence_ids))
                    alternatives.append(FactAlternative(value=value, evidence_ids=ids))
                first = supported[0][1]
                merged = ExtractedFact(fact_id=uuid4(), subject_id=first.subject_id, category=first.category, label=first.label,
                    state="conflicting", value=None, evidence_ids=tuple(dict.fromkeys(e for a in alternatives for e in a.evidence_ids)),
                    scope_document_refs=tuple(dict.fromkeys(r for _, f in supported for r in f.scope_document_refs)),
                    alternatives=tuple(alternatives), reason="这些资料对同一事项有不同说法，尚不能替您选定。")
                facts.append(merged)
                for key, _ in supported: key_to_fact[key] = merged
            else:
                # Keep per-document scopes, including local missing alongside another source's known value.
                for key, fact in supported:
                    facts.append(fact)
                    key_to_fact[key] = fact
                if len(values) > 1:
                    first = supported[0][1]
                    facts.append(ExtractedFact(fact_id=uuid4(), subject_id=first.subject_id, category=first.category,
                        label=first.label, state="unknown", value=None, evidence_ids=(),
                        scope_document_refs=tuple(dict.fromkeys(r for _, f in supported for r in f.scope_document_refs)),
                        alternatives=(), reason="资料存在不同表述，尚不能确定是互补要求还是冲突，请核实。"))
            for key, fact in entries:
                if fact.state != FactState.supported:
                    facts.append(fact)
                    key_to_fact[key] = fact
        # An empty/incomplete model extraction cannot silently become an answered result.
        for subject in subjects:
            present = {f.category for f in facts if f.subject_id == subject.subject_id}
            for category in sorted(wanted - present):
                facts.append(ExtractedFact(fact_id=uuid4(), subject_id=subject.subject_id,
                    category=category, label=LABELS[category], state="unknown", value=None,
                    evidence_ids=(), scope_document_refs=subject.document_refs, alternatives=(),
                    reason="尚未取得这项信息的可靠提取结果，不能据此判断原文缺失。"))
        issues = []
        for fact in facts:
            if fact.state == FactState.supported:
                continue
            known_elsewhere = any(f.subject_id == fact.subject_id and f.category == fact.category and f.state == FactState.supported for f in facts)
            blocked = fact.category in wanted and not known_elsewhere
            kind = {FactState.missing: "missing", FactState.unknown: "uncertain", FactState.conflicting: "conflict"}[fact.state]
            issues.append(UnderstandingIssue(issue_id=uuid4(), kind=kind, message=f"{fact.label}：{fact.reason}",
                fact_ids=(fact.fact_id,), document_refs=fact.scope_document_refs,
                question=f"请补充关于{fact.label}的完整资料，或向发布方核实。" if blocked else None, blocks_answer=blocked))
        if view.failures:
            issues.append(UnderstandingIssue(issue_id=uuid4(), kind="source_warning",
                message="此次获取还有来源未能读取；以下结论只针对已读取资料，不能代表所有来源。", fact_ids=(),
                document_refs=selected, question=None, blocks_answer=False))
        for doc in aliases.values():
            if doc.source.verification.status in {"unverified", "failed"} or doc.completeness != "full":
                issues.append(UnderstandingIssue(issue_id=uuid4(), kind="source_warning",
                    message="资料来源尚未核实或范围不完整，请留意原文范围。", fact_ids=(),
                    document_refs=(doc.ref,), question=None, blocks_answer=False))
        risk = unsafe_source_requirement or any(w in (request.question or "") for w in ("停药", "加量", "剂量", "诊断", "转账", "验证码", "密码"))
        if risk:
            issues.append(UnderstandingIssue(issue_id=uuid4(), kind="risk", message="通知不能决定个人用药或资金操作。请向相应专业人员核实，不要自行改变用药或提供账户凭据。",
                fact_ids=(), document_refs=selected, question=None, blocks_answer=True))
        # The final summary never accepts arbitrary model prose. Supported literal values
        # are put into short, accessible labeled statements; explanations remain tagged.
        relevant = [f for f in facts if f.category in wanted]
        def render(fact):
            related = tuple(i.issue_id for i in issues if fact.fact_id in i.fact_ids)
            explanation = plain_explanation(fact.category, fact.value) if fact.state == FactState.supported else None
            if fact.state == FactState.supported:
                text = explanation or f"{fact.label}：{fact.value}"
            elif fact.state == FactState.conflicting:
                text = f"{fact.label}有不同说法，请核实。"
            else:
                text = f"{fact.label}：{fact.reason}"
            if len(text) > 500:
                raise AppError("DOCUMENT_OUTPUT_BUDGET", "资料说明过长，请缩小问题范围。", 422)
            return GroundedText(text=text, kind="explanation" if explanation else "source_statement", fact_ids=(fact.fact_id,), issue_ids=related)
        summary = [render(f) for f in relevant[:8]]
        answer = list(summary) if request.operation in {"ask", "explain"} else []
        # Accept an explanation only when its content remains an exact supported value.
        # Otherwise safe labeled statements above are retained (no silent invented paraphrase).
        for proposed in candidates.answer:
            referenced = [key_to_fact[k] for k in proposed.fact_keys if k in key_to_fact]
            if proposed.kind == "explanation" and referenced and all(f.state == FactState.supported for f in referenced):
                if proposed.text in {f.value for f in referenced}:
                    answer = [GroundedText(text=proposed.text, kind="explanation",
                        fact_ids=tuple(f.fact_id for f in referenced), issue_ids=())] + answer[:7]
        actions = []
        if not risk:
            for f in relevant:
                if f.category in {"materials", "requirement"} and f.state == FactState.supported:
                    actions.append(ActionItem(action_id=uuid4(), text=f.value, kind="source_requirement", fact_ids=(f.fact_id,), issue_ids=()))
            for i in issues:
                if i.blocks_answer and i.question:
                    actions.append(ActionItem(action_id=uuid4(), text=i.question, kind="verification_step", fact_ids=i.fact_ids, issue_ids=(i.issue_id,)))
        blocking = [i for i in issues if i.blocks_answer]
        status = "answered"
        if risk: status = "risk_limited"
        elif any(i.kind == "conflict" for i in blocking): status = "source_conflict"
        elif blocking: status = "partial_answer" if any(f.state == FactState.supported for f in relevant) else "needs_clarification"
        used = {e for f in facts for e in f.evidence_ids}
        result = UnderstandingResult(result_id=uuid4(), snapshot_id=view.snapshot.snapshot_id,
            selected_documents=selected, operation=request.operation, status=status,
            message="以下仅根据所选资料解释；模拟资料不是真实通知。" if any(d.source.is_mock for d in aliases.values()) else "以下仅根据所选资料解释。",
            plain_summary=tuple(summary), answer=tuple(answer), subjects=tuple(subjects), important_facts=tuple(facts),
            action_items=tuple(actions[:12]), issues=tuple(issues), evidence=tuple(e for e in evidence_by_span.values() if e.evidence_id in used),
            sources=tuple(display(d) for d in aliases.values()), provenance=GenerationProvenance(
                llm_mode="mock" if self.llm.is_mock else "openai_compatible",
                contains_mock_documents=any(d.source.is_mock for d in aliases.values()),
                is_mock=self.llm.is_mock or any(d.source.is_mock for d in aliases.values())), created_at=datetime.now(timezone.utc))
        return validate_result(result, view)

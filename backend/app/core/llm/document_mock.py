"""Deterministic document mock. Never reads evaluation expectations."""
from app.core.document_rules import field_values, requested_fields, event_code, LABELS
from app.schemas.document_candidates import (DocumentCandidates, CandidateSubject, CandidateFact,
                                             CandidateCitation, CandidateText)


def mock_document_candidates(request):
    subjects, facts, groups = [], [], {}
    wanted = requested_fields(request.question, request.operation)
    for doc in request.documents:
        group = event_code(doc.raw_text) or doc.key
        groups.setdefault(group, []).append(doc)
    for i, docs in enumerate(groups.values()):
        subject = CandidateSubject(key=f"s{i}", label=docs[0].title, document_keys=tuple(d.key for d in docs))
        subjects.append(subject)
        for doc in docs:
            extracted = field_values(doc)
            for category, value, paragraph in extracted:
                facts.append(CandidateFact(key=f"f{len(facts)}", subject_key=subject.key, category=category,
                                           label=LABELS[category], state="supported", value=value,
                                           document_keys=(doc.key,), citations=(CandidateCitation(document_key=doc.key,
                                           paragraph_id=paragraph.paragraph_id, quote=paragraph.text,
                                           start_char=paragraph.start_char),), reason=None))
            present = {c for c, _, _ in extracted}
            for category in sorted(wanted - present):
                facts.append(CandidateFact(key=f"f{len(facts)}", subject_key=subject.key, category=category,
                                           label=LABELS[category], state="missing" if doc.completeness == "full" else "unknown",
                                           value=None, document_keys=(doc.key,), citations=(), reason="现有资料未找到这一项。"))
    # No truncation: an oversized extraction fails the same contract as real output.
    summary = tuple(CandidateText(text=f.value, kind="source_statement", fact_keys=(f.key,))
                    for f in facts if f.value and f.category in wanted)[:8]
    actions = tuple(CandidateText(text=f.value, kind="source_statement", fact_keys=(f.key,))
                    for f in facts if f.value and f.category in {"materials", "requirement"})[:12]
    return DocumentCandidates(subjects=tuple(subjects), facts=tuple(facts), summary=summary,
                              answer=summary if request.operation in {"ask", "explain"} else (), actions=actions)

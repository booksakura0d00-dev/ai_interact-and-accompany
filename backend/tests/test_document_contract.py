import asyncio
from uuid import uuid4
import pytest
from pydantic import ValidationError
from app.core.document_processing import ingest_provided, locate_evidence, validate_result
from app.core.information_understanding import InformationUnderstandingService
from app.core.llm.mock import MockLLM
from app.schemas.document import *
from app.schemas.document_candidates import DocumentCandidates
from document_fixtures import document, view


def result():
    bundle = view()
    value = asyncio.run(InformationUnderstandingService(MockLLM()).understand(bundle,
        selected_documents=bundle.snapshot.document_refs, operation="ask", question="几点，在什么地方？"))
    return bundle, value


def test_normal_graph_and_json_round_trip():
    bundle, value = result()
    assert UnderstandingResult.model_validate_json(value.model_dump_json()) == value
    assert SnapshotView.model_validate_json(bundle.model_dump_json()) == bundle
    assert value.provenance.is_mock and value.evidence


@pytest.mark.parametrize("field,value", [("unexpected", 1), ("version", "bad-uuid"), ("document_id", 42),
    ("content_sha256", "F" * 64), ("content_sha256", "0" * 63), ("content_sha256", "0" * 64),
    ("completeness", "verified"), ("raw_text", "x" * 12001), ("title_is_generated", "false")])
def test_invalid_document_fields(field, value):
    data = document().model_dump()
    data[field] = value
    with pytest.raises(ValidationError): Document.model_validate(data)


@pytest.mark.parametrize("text", ["", "  \r\n", "字" * 12001, 7])
def test_invalid_raw_text(text):
    with pytest.raises(ValidationError): ProvidedText(text=text)


def test_immutable_nested_objects_and_tuple_collections():
    doc = document()
    for obj, field, value in [(doc, "title", "changed"), (doc.source, "is_mock", False),
                              (doc.paragraphs[0], "start_char", 8), (doc.source.verification, "status", "verified")]:
        with pytest.raises(ValidationError): setattr(obj, field, value)
    assert isinstance(doc.paragraphs, tuple)
    with pytest.raises(AttributeError): doc.paragraphs.append(doc.paragraphs[0])


@pytest.mark.parametrize("completeness", ["full", "excerpt", "unknown"])
def test_provided_completeness_does_not_verify_source(completeness):
    doc = ingest_provided(ProvidedText(text="收到一份通知", completeness=completeness))
    assert doc.completeness == completeness
    assert doc.source.verification.status == "unverified" and doc.source.url is None
    assert not doc.source.is_mock


def test_default_unknown_and_invalid_null():
    assert ProvidedText(text="通知").completeness == "unknown"
    with pytest.raises(ValidationError): ProvidedText(text="通知", completeness=None)


def test_snapshot_reference_uniqueness_and_mismatch():
    bundle = view()
    with pytest.raises(ValidationError):
        DocumentSnapshot(snapshot_id=uuid4(), session_id=uuid4(), created_at=bundle.snapshot.created_at,
                         document_refs=bundle.snapshot.document_refs * 2)
    data = bundle.model_dump()
    data["snapshot"]["document_refs"][0]["version"] = uuid4()
    with pytest.raises(ValidationError): SnapshotView.model_validate(data)


def fact_data(state="supported"):
    doc = document()
    return dict(fact_id=uuid4(), subject_id="activity", category="event_time", label="时间", state=state,
                value="09:00" if state == "supported" else None, evidence_ids=(uuid4(),) if state == "supported" else (),
                scope_document_refs=(doc.ref,), alternatives=(), reason=None if state == "supported" else "待核实")


@pytest.mark.parametrize("state", ["supported", "missing", "unknown"])
def test_fact_states(state):
    assert ExtractedFact(**fact_data(state)).state == state


@pytest.mark.parametrize("update", [{"evidence_ids": ()}, {"value": None}, {"state": "known"},
    {"state": "conflicting", "value": None, "reason": "冲突"}, {"state": "unknown", "value": "瞎猜", "reason": "待定"}])
def test_fact_state_invariants(update):
    with pytest.raises(ValidationError): ExtractedFact(**{**fact_data(), **update})


def test_conflicting_requires_union_and_distinct_values():
    a, b = uuid4(), uuid4()
    data = {**fact_data("conflicting"), "evidence_ids": (a, b), "alternatives": (
        FactAlternative(value="09:00", evidence_ids=(a,)), FactAlternative(value="10:00", evidence_ids=(b,)))}
    assert ExtractedFact(**data).state == "conflicting"
    with pytest.raises(ValidationError): ExtractedFact(**{**data, "evidence_ids": (a,)})


def test_result_orphan_evidence_provenance_and_action_are_rejected():
    _, value = result()
    for mutate in [lambda d: d["important_facts"][0].update(evidence_ids=[uuid4()]),
                   lambda d: d["provenance"].update(is_mock=False),
                   lambda d: d["plain_summary"][0].update(fact_ids=[uuid4()]),
                   lambda d: d["sources"][0]["document_ref"].update(version=uuid4())]:
        data = value.model_dump()
        mutate(data)
        with pytest.raises(ValidationError): UnderstandingResult.model_validate(data)


def test_model_copy_bypass_is_revalidated_at_boundary():
    bundle, value = result()
    forged = value.model_copy(update={"snapshot_id": uuid4()})
    from app.core.errors import AppError
    with pytest.raises(AppError): validate_result(forged, bundle)


def test_frozen_failure_details_and_fetch_invariants():
    failure = SourceFailure(source_id=None, title=None, url=None, is_mock=True,
                            error=FrozenErrorDetail(code="TIMEOUT", message="模拟失败", retryable=True))
    with pytest.raises(ValidationError): failure.error.code = "changed"
    with pytest.raises(ValidationError): DocumentFetchResult(status="ok", documents=(), failures=(failure,), message=None)
    assert DocumentFetchResult(status="unavailable", documents=(), failures=(failure,), message=None)


def test_candidate_cannot_supply_internal_ids_or_confidence():
    for key in ("document_id", "evidence_id", "fact_id", "confidence", "verification"):
        with pytest.raises(ValidationError):
            DocumentCandidates.model_validate({"subjects": [], "facts": [], "summary": [], "answer": [], "actions": [], key: str(uuid4())})


def test_hash_trailing_newline_rejected():
    doc = document()
    with pytest.raises(ValidationError):
        DocumentRef(document_id=doc.document_id, version=doc.version, content_sha256=doc.content_sha256 + "\n")


def test_publication_utc_round_trip_and_explicit_unsupported_cross_day_pair():
    source = document().source.model_dump()
    source.update(published_at="2026-12-02T12:00:00+08:00", published_date="2026-12-02")
    metadata = SourceMetadata.model_validate(source)
    assert metadata.published_at.hour == 4
    assert SourceMetadata.model_validate_json(metadata.model_dump_json()) == metadata
    source.update(published_at="2026-12-02T01:00:00+08:00")
    with pytest.raises(ValidationError, match="source-timezone contract decision"):
        SourceMetadata.model_validate(source)

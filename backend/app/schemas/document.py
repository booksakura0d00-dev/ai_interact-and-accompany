"""Immutable information-understanding contracts. No session or HTTP integration."""
from datetime import date, datetime, timezone
from enum import Enum
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (AfterValidator, AwareDatetime, ConfigDict, Field, HttpUrl,
                      StrictBool, StrictInt, StringConstraints, model_validator)
from app.schemas.common import Contract, ErrorDetail


def nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("Text must not be blank")
    return value


def text_type(limit):
    return Annotated[str, StringConstraints(strict=True, min_length=1, max_length=limit), AfterValidator(nonblank)]


ShortText = text_type(2000)
RawText = text_type(12000)
Title = text_type(200)
Label = text_type(100)
LocalID = text_type(64)
Sentence = text_type(500)
ContentHash = Annotated[str, StringConstraints(strict=True, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]
Timestamp = Annotated[AwareDatetime, AfterValidator(lambda dt: dt.astimezone(timezone.utc))]
Offset = Annotated[StrictInt, Field(ge=0)]


class FrozenContract(Contract):
    model_config = ConfigDict(frozen=True, revalidate_instances="always", validate_default=True)


class Completeness(str, Enum):
    full = "full"
    excerpt = "excerpt"
    unknown = "unknown"


class FactState(str, Enum):
    supported = "supported"
    missing = "missing"
    conflicting = "conflicting"
    unknown = "unknown"


class FactCategory(str, Enum):
    event_date = "event_date"
    event_time = "event_time"
    publication_date = "publication_date"
    registration_start = "registration_start"
    registration_deadline = "registration_deadline"
    location = "location"
    audience = "audience"
    materials = "materials"
    requirement = "requirement"
    fee = "fee"
    capacity = "capacity"
    precaution = "precaution"
    term = "term"
    other = "other"


Operation = Literal["summarize", "extract", "explain", "ask"]
ResultStatus = Literal["answered", "partial_answer", "needs_clarification", "source_conflict", "risk_limited"]


def unique(values):
    if len(set(values)) != len(values):
        raise ValueError("Duplicate identifier or reference")


class SourceVerification(FrozenContract):
    status: Literal["unverified", "verified", "failed", "mock_only"]
    checked_at: Timestamp | None
    method: ShortText | None
    note: ShortText | None

    @model_validator(mode="after")
    def checked(self):
        if self.status in {"verified", "failed"} and any(v is None for v in (self.checked_at, self.method, self.note)):
            raise ValueError("Verification requires time, method and note")
        return self


class SourceMetadata(FrozenContract):
    origin: Literal["user_provided", "retrieved", "mock"]
    source_id: Title
    source_version: Title | None
    publisher: Title | None
    url: HttpUrl | None
    published_at: Timestamp | None
    published_date: date | None
    text_acquisition: Literal["pasted", "extracted", "synthetic"]
    verification: SourceVerification
    is_mock: StrictBool

    @model_validator(mode="before")
    @classmethod
    def publication_date_matches(cls, data):
        if isinstance(data, dict) and data.get("published_at") and data.get("published_date"):
            dt = data["published_at"]
            if isinstance(dt, str):
                dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
            day = data["published_date"]
            if isinstance(day, str):
                day = date.fromisoformat(day)
            if isinstance(dt, datetime) and dt.date() != day:
                raise ValueError("Publication date disagrees with source timestamp")
            # Contract has no source timezone field after UTC serialization. Reject the
            # ambiguous cross-day pair instead of accepting an object that cannot round-trip.
            if isinstance(dt, datetime) and dt.tzinfo is not None and dt.astimezone(timezone.utc).date() != day:
                raise ValueError("Cross-day publication metadata requires a source-timezone contract decision")
        return data

    @model_validator(mode="after")
    def flags(self):
        if self.is_mock != (self.origin == "mock") or self.is_mock != (self.verification.status == "mock_only"):
            raise ValueError("Inconsistent mock provenance")
        if self.origin == "user_provided" and self.verification.status != "unverified":
            raise ValueError("Pasted material cannot assert verification")
        return self


class DocumentRef(FrozenContract):
    document_id: UUID
    version: UUID
    content_sha256: ContentHash


Refs = Annotated[tuple[DocumentRef, ...], Field(min_length=1, max_length=3)]


def unique_refs(refs):
    unique([(r.document_id, r.version) for r in refs])


class DocumentParagraph(FrozenContract):
    paragraph_id: LocalID
    text: RawText
    start_char: Offset
    end_char: Offset

    @model_validator(mode="after")
    def interval(self):
        if self.end_char <= self.start_char or self.end_char - self.start_char != len(self.text):
            raise ValueError("Invalid paragraph interval")
        return self


class RevisionRelation(FrozenContract):
    replaces: DocumentRef
    fields: Annotated[tuple[LocalID, ...], Field(min_length=1, max_length=40)]
    status: Literal["unverified", "verified", "mock_only"]
    basis_quote: ShortText
    checked_at: Timestamp | None
    note: ShortText

    @model_validator(mode="after")
    def checked(self):
        unique(self.fields)
        if self.status == "verified" and self.checked_at is None:
            raise ValueError("Verified revision requires time")
        return self


class Document(FrozenContract):
    schema_version: Literal["1.0"] = "1.0"
    document_id: UUID
    version: UUID
    title: Title
    title_is_generated: StrictBool
    raw_text: RawText
    content_sha256: ContentHash
    paragraphs: Annotated[tuple[DocumentParagraph, ...], Field(min_length=1, max_length=100)]
    source: SourceMetadata
    retrieved_at: Timestamp
    completeness: Completeness
    revision_relations: tuple[RevisionRelation, ...] = ()

    @property
    def ref(self):
        return DocumentRef(document_id=self.document_id, version=self.version, content_sha256=self.content_sha256)

    @model_validator(mode="after")
    def original_integrity(self):
        if sha256(self.raw_text.encode("utf-8")).hexdigest() != self.content_sha256:
            raise ValueError("Content hash mismatch")
        unique([p.paragraph_id for p in self.paragraphs])
        end = 0
        for p in self.paragraphs:
            if p.start_char < end or self.raw_text[end:p.start_char].strip() or self.raw_text[p.start_char:p.end_char] != p.text:
                raise ValueError("Paragraph coverage or exact text mismatch")
            end = p.end_char
        if self.raw_text[end:].strip():
            raise ValueError("Uncovered original text")
        for revision in self.revision_relations:
            if revision.basis_quote not in self.raw_text or revision.replaces == self.ref:
                raise ValueError("Invalid revision evidence")
            if (self.source.is_mock and revision.status == "verified") or (not self.source.is_mock and revision.status == "mock_only"):
                raise ValueError("Invalid revision provenance")
        return self


class Evidence(FrozenContract):
    evidence_id: UUID
    document_ref: DocumentRef
    paragraph_id: LocalID
    start_char: Offset
    end_char: Offset
    quote: ShortText

    @model_validator(mode="after")
    def interval(self):
        if self.end_char <= self.start_char or self.end_char - self.start_char != len(self.quote):
            raise ValueError("Invalid evidence interval")
        return self


EvidenceIDs = Annotated[tuple[UUID, ...], Field(max_length=80)]


class FactAlternative(FrozenContract):
    value: ShortText
    evidence_ids: Annotated[tuple[UUID, ...], Field(min_length=1, max_length=80)]

    @model_validator(mode="after")
    def ids(self):
        unique(self.evidence_ids)
        return self


class ExtractedFact(FrozenContract):
    fact_id: UUID
    subject_id: LocalID
    category: FactCategory
    label: Label
    state: FactState
    value: ShortText | None
    evidence_ids: EvidenceIDs
    scope_document_refs: Refs
    alternatives: Annotated[tuple[FactAlternative, ...], Field(max_length=40)] = ()
    reason: ShortText | None

    @model_validator(mode="after")
    def state_rules(self):
        unique_refs(self.scope_document_refs)
        unique(self.evidence_ids)
        if self.state == FactState.supported:
            if self.value is None or not self.evidence_ids or self.alternatives:
                raise ValueError("Supported fact requires value and evidence only")
        else:
            if self.value is not None or self.reason is None:
                raise ValueError("Uncertain facts require null value and reason")
            if self.state == FactState.conflicting:
                if len(self.alternatives) < 2:
                    raise ValueError("Conflict requires alternatives")
                unique([a.value for a in self.alternatives])
                if set(self.evidence_ids) != {e for a in self.alternatives for e in a.evidence_ids}:
                    raise ValueError("Conflict evidence union mismatch")
            elif self.alternatives:
                raise ValueError("Only conflicting facts have alternatives")
        return self


class Subject(FrozenContract):
    subject_id: LocalID
    label: ShortText
    document_refs: Refs

    @model_validator(mode="after")
    def refs(self):
        unique_refs(self.document_refs)
        return self


class GroundedText(FrozenContract):
    text: Sentence
    kind: Literal["source_statement", "explanation", "system_notice"]
    fact_ids: Annotated[tuple[UUID, ...], Field(max_length=40)]
    issue_ids: Annotated[tuple[UUID, ...], Field(max_length=20)]

    @model_validator(mode="after")
    def references(self):
        unique(self.fact_ids)
        unique(self.issue_ids)
        if self.kind != "system_notice" and not self.fact_ids:
            raise ValueError("Source statements and explanations require facts")
        return self


class ActionItem(FrozenContract):
    action_id: UUID
    text: Sentence
    kind: Literal["source_requirement", "verification_step"]
    fact_ids: Annotated[tuple[UUID, ...], Field(max_length=40)]
    issue_ids: Annotated[tuple[UUID, ...], Field(max_length=20)]

    @model_validator(mode="after")
    def references(self):
        unique(self.fact_ids)
        unique(self.issue_ids)
        if self.kind == "source_requirement" and not self.fact_ids:
            raise ValueError("Source action requires facts")
        if self.kind == "verification_step" and not self.issue_ids:
            raise ValueError("Verification action requires issue")
        return self


class UnderstandingIssue(FrozenContract):
    issue_id: UUID
    kind: Literal["missing", "conflict", "uncertain", "source_warning", "risk"]
    message: ShortText
    fact_ids: Annotated[tuple[UUID, ...], Field(max_length=40)]
    document_refs: Refs
    question: ShortText | None
    blocks_answer: StrictBool

    @model_validator(mode="after")
    def refs(self):
        unique(self.fact_ids)
        unique_refs(self.document_refs)
        if self.kind in {"missing", "conflict", "uncertain"} and not self.fact_ids:
            raise ValueError("Fact issue requires facts")
        return self


class DocumentDisplay(FrozenContract):
    document_ref: DocumentRef
    title: Title
    title_is_generated: StrictBool
    source: SourceMetadata
    retrieved_at: Timestamp
    completeness: Completeness


class GenerationProvenance(FrozenContract):
    llm_mode: Literal["mock", "openai_compatible"]
    contains_mock_documents: StrictBool
    is_mock: StrictBool

    @model_validator(mode="after")
    def consistent(self):
        if self.is_mock != (self.llm_mode == "mock" or self.contains_mock_documents):
            raise ValueError("Incorrect result provenance")
        return self


class UnderstandingResult(FrozenContract):
    schema_version: Literal["1.0"] = "1.0"
    result_id: UUID
    snapshot_id: UUID
    selected_documents: Refs
    operation: Operation
    status: ResultStatus
    message: ShortText
    plain_summary: Annotated[tuple[GroundedText, ...], Field(max_length=8)]
    answer: Annotated[tuple[GroundedText, ...], Field(max_length=8)]
    subjects: Annotated[tuple[Subject, ...], Field(min_length=1, max_length=3)]
    important_facts: Annotated[tuple[ExtractedFact, ...], Field(max_length=40)]
    action_items: Annotated[tuple[ActionItem, ...], Field(max_length=12)]
    issues: Annotated[tuple[UnderstandingIssue, ...], Field(max_length=20)]
    evidence: Annotated[tuple[Evidence, ...], Field(max_length=80)]
    sources: Annotated[tuple[DocumentDisplay, ...], Field(min_length=1, max_length=3)]
    provenance: GenerationProvenance
    created_at: Timestamp

    @model_validator(mode="after")
    def graph(self):
        unique_refs(self.selected_documents)
        selected = set(self.selected_documents)
        unique_refs([s.document_ref for s in self.sources])
        if {s.document_ref for s in self.sources} != selected:
            raise ValueError("Displayed sources must match selected scope")
        if self.provenance.contains_mock_documents != any(s.source.is_mock for s in self.sources):
            raise ValueError("Mock provenance does not match documents")
        unique([s.subject_id for s in self.subjects])
        unique([self.result_id] + [e.evidence_id for e in self.evidence] + [f.fact_id for f in self.important_facts]
               + [i.issue_id for i in self.issues] + [a.action_id for a in self.action_items])
        subjects = {s.subject_id: s for s in self.subjects}
        facts = {f.fact_id: f for f in self.important_facts}
        evidence = {e.evidence_id: e for e in self.evidence}
        issues = {i.issue_id: i for i in self.issues}
        sources = {s.document_ref: s for s in self.sources}
        if sum(len(e.quote) for e in self.evidence) > 6000:
            raise ValueError("Evidence text budget exceeded")
        if any(not set(s.document_refs) <= selected for s in self.subjects):
            raise ValueError("Subject outside selected scope")
        if any(e.document_ref not in selected for e in self.evidence):
            raise ValueError("Evidence outside selected scope")
        for fact in self.important_facts:
            subject = subjects.get(fact.subject_id)
            if subject is None or not set(fact.scope_document_refs) <= set(subject.document_refs):
                raise ValueError("Invalid fact subject scope")
            if any(e not in evidence or evidence[e].document_ref not in fact.scope_document_refs for e in fact.evidence_ids):
                raise ValueError("Invalid fact evidence reference")
            if fact.state == FactState.missing and any(sources[r].completeness != Completeness.full for r in fact.scope_document_refs):
                raise ValueError("Missing requires declared full documents")
        state_for = {"missing": FactState.missing, "conflict": FactState.conflicting, "uncertain": FactState.unknown}
        for issue in self.issues:
            if not set(issue.document_refs) <= selected or any(f not in facts for f in issue.fact_ids):
                raise ValueError("Invalid issue reference")
            if issue.kind in state_for and any(facts[f].state != state_for[issue.kind] for f in issue.fact_ids):
                raise ValueError("Issue and fact states disagree")
            if any(not set(facts[f].scope_document_refs) <= set(issue.document_refs) for f in issue.fact_ids):
                raise ValueError("Issue scope mismatch")
        for item in (*self.plain_summary, *self.answer, *self.action_items):
            if any(f not in facts for f in item.fact_ids) or any(i not in issues for i in item.issue_ids):
                raise ValueError("Invalid text or action reference")
            if item.kind == "source_requirement" and any(facts[f].state != FactState.supported for f in item.fact_ids):
                raise ValueError("Action cannot execute uncertain facts")
        for fact in self.important_facts:
            if fact.state != FactState.supported and not any(fact.fact_id in i.fact_ids for i in self.issues):
                raise ValueError("Uncertain fact requires visible issue")
        blocked = [i for i in self.issues if i.blocks_answer]
        if self.status == "answered" and blocked:
            raise ValueError("Answered result cannot hide blocking issues")
        if self.status == "source_conflict" and not any(i.kind == "conflict" for i in blocked):
            raise ValueError("Conflict status requires blocking conflict")
        if self.status == "risk_limited" and not any(i.kind == "risk" for i in self.issues):
            raise ValueError("Risk status requires risk issue")
        return self


class DocumentSnapshot(FrozenContract):
    schema_version: Literal["1.0"] = "1.0"
    snapshot_id: UUID
    session_id: UUID
    document_refs: Refs
    created_at: Timestamp

    @model_validator(mode="after")
    def refs(self):
        unique_refs(self.document_refs)
        return self


class FrozenErrorDetail(ErrorDetail):
    model_config = ConfigDict(frozen=True, revalidate_instances="always")


class SourceFailure(FrozenContract):
    source_id: Title | None
    title: Title | None
    url: HttpUrl | None
    is_mock: StrictBool
    error: FrozenErrorDetail


class RevisionInput(FrozenContract):
    replaces_source_id: Title
    replaces_source_version: Title | None
    fields: Annotated[tuple[LocalID, ...], Field(min_length=1, max_length=40)]
    status: Literal["unverified", "verified", "mock_only"]
    basis_quote: ShortText
    checked_at: Timestamp | None
    note: ShortText

    @model_validator(mode="after")
    def checked(self):
        unique(self.fields)
        if self.status == "verified" and self.checked_at is None:
            raise ValueError("Revision verification requires time")
        return self


class DocumentInput(FrozenContract):
    source: SourceMetadata
    title: Title
    title_is_generated: StrictBool
    raw_text: RawText
    paragraphs: Annotated[tuple[DocumentParagraph, ...], Field(min_length=1, max_length=100)] | None
    retrieved_at: Timestamp
    completeness: Completeness
    revision_inputs: tuple[RevisionInput, ...]


class ProvidedText(FrozenContract):
    text: RawText
    title: Title | None = None
    url: HttpUrl | None = None
    completeness: Completeness = Completeness.unknown


class DocumentFetchResult(FrozenContract):
    status: Literal["ok", "partial", "no_results", "unavailable"]
    documents: Annotated[tuple[DocumentInput, ...], Field(max_length=3)]
    failures: Annotated[tuple[SourceFailure, ...], Field(max_length=3)]
    message: ShortText | None

    @model_validator(mode="after")
    def state(self):
        actual = ("partial" if self.failures else "ok") if self.documents else ("unavailable" if self.failures else "no_results")
        if self.status != actual:
            raise ValueError("Fetch status disagrees with items")
        return self


class SnapshotView(FrozenContract):
    snapshot: DocumentSnapshot
    documents: Annotated[tuple[Document, ...], Field(min_length=1, max_length=3)]
    failures: Annotated[tuple[SourceFailure, ...], Field(max_length=3)]

    @model_validator(mode="after")
    def scope(self):
        unique_refs([d.ref for d in self.documents])
        if set(self.snapshot.document_refs) != {d.ref for d in self.documents}:
            raise ValueError("Snapshot documents mismatch")
        if sum(len(d.raw_text) for d in self.documents) > 36000:
            raise ValueError("Snapshot text budget exceeded")
        return self


class DocumentLoadResponse(FrozenContract):
    schema_version: Literal["1.0"] = "1.0"
    status: Literal["loaded", "partial", "no_results", "source_unavailable"]
    session_id: UUID
    snapshot_id: UUID | None
    documents: Annotated[tuple[DocumentDisplay, ...], Field(max_length=3)]
    failures: Annotated[tuple[SourceFailure, ...], Field(max_length=3)]
    message: ShortText
    contains_mock_documents: StrictBool

    @model_validator(mode="after")
    def consistent(self):
        actual = ("partial" if self.failures else "loaded") if self.documents else ("source_unavailable" if self.failures else "no_results")
        if self.status != actual or (self.snapshot_id is not None) != bool(self.documents):
            raise ValueError("Load result inconsistent")
        if self.contains_mock_documents != any(d.source.is_mock for d in self.documents):
            raise ValueError("Load provenance inconsistent")
        unique_refs([d.document_ref for d in self.documents])
        return self


class DocumentChatResponse(FrozenContract):
    schema_version: Literal["1.0"] = "1.0"
    session_id: UUID
    turn: Annotated[StrictInt, Field(ge=0)]
    result: UnderstandingResult


class DocumentTurn(FrozenContract):
    role: Literal["user", "assistant"]
    content: ShortText
    snapshot_id: UUID
    selected_documents: Refs


class ProvidedDocumentsRequest(FrozenContract):
    mode: Literal["provided_text"]
    session_id: UUID | None = None
    documents: Annotated[tuple[ProvidedText, ...], Field(min_length=1, max_length=3)]


class SearchDocumentsRequest(FrozenContract):
    mode: Literal["search"]
    session_id: UUID | None = None
    query: ShortText
    limit: Annotated[StrictInt, Field(ge=1, le=3)] = 3


class DocumentChatRequest(FrozenContract):
    session_id: UUID
    snapshot_id: UUID
    selected_documents: Refs
    operation: Operation
    question: ShortText | None

    @model_validator(mode="after")
    def question_required(self):
        unique_refs(self.selected_documents)
        if self.operation in {"ask", "explain"} and self.question is None:
            raise ValueError("Question required")
        return self


DocumentsRequest = Annotated[ProvidedDocumentsRequest | SearchDocumentsRequest, Field(discriminator="mode")]

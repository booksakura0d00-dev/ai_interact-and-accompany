"""Untrusted LLM wire format: local keys only, never internal UUIDs or verification."""
from typing import Annotated, Literal
from pydantic import Field, StringConstraints, StrictBool, model_validator
from app.schemas.document import (FrozenContract, FactCategory, FactState, Operation,
                                  ShortText, Sentence, Title, RawText, Offset,
                                  DocumentParagraph, Completeness, unique)

Key = Annotated[str, StringConstraints(strict=True, pattern=r"^[a-z][a-z0-9_]{0,31}$")]


class ModelDocument(FrozenContract):
    key: Key
    title: Title
    raw_text: RawText
    paragraphs: Annotated[tuple[DocumentParagraph, ...], Field(min_length=1, max_length=100)]
    completeness: Completeness
    is_mock: StrictBool


class ModelHistory(FrozenContract):
    role: Literal["user", "assistant"]
    content: ShortText


class DocumentModelRequest(FrozenContract):
    documents: Annotated[tuple[ModelDocument, ...], Field(min_length=1, max_length=3)]
    operation: Operation
    question: ShortText | None
    history: Annotated[tuple[ModelHistory, ...], Field(max_length=20)] = ()
    # Explicit caller assertion for synthetic questions/history as well as documents.
    # No HTTP route exposes this flag. Real-user consent/redaction is a later batch.
    synthetic_input: StrictBool = False

    @model_validator(mode="after")
    def keys(self):
        unique([d.key for d in self.documents])
        if self.operation in {"ask", "explain"} and self.question is None:
            raise ValueError("Question required")
        return self


class CandidateCitation(FrozenContract):
    document_key: Key
    paragraph_id: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=64)]
    quote: ShortText
    start_char: Offset | None = None


class CandidateSubject(FrozenContract):
    key: Key
    label: Title
    document_keys: Annotated[tuple[Key, ...], Field(min_length=1, max_length=3)]


class CandidateFact(FrozenContract):
    key: Key
    subject_key: Key
    category: FactCategory
    label: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=100)]
    state: FactState
    value: ShortText | None
    document_keys: Annotated[tuple[Key, ...], Field(min_length=1, max_length=3)]
    citations: Annotated[tuple[CandidateCitation, ...], Field(max_length=8)]
    reason: ShortText | None

    @model_validator(mode="after")
    def state_rules(self):
        unique(self.document_keys)
        if self.state == FactState.conflicting:
            raise ValueError("Return separate supported candidates; service constructs conflicts")
        if self.state == FactState.supported:
            if self.value is None or not self.citations:
                raise ValueError("Supported candidate needs value and citations")
        elif self.value is not None or self.reason is None:
            raise ValueError("Uncertain candidate requires null value and reason")
        return self


class CandidateText(FrozenContract):
    text: Sentence
    kind: Literal["source_statement", "explanation"]
    fact_keys: Annotated[tuple[Key, ...], Field(min_length=1, max_length=40)]


class DocumentCandidates(FrozenContract):
    subjects: Annotated[tuple[CandidateSubject, ...], Field(min_length=1, max_length=3)]
    facts: Annotated[tuple[CandidateFact, ...], Field(max_length=40)]
    summary: Annotated[tuple[CandidateText, ...], Field(max_length=8)]
    answer: Annotated[tuple[CandidateText, ...], Field(max_length=8)]
    actions: Annotated[tuple[CandidateText, ...], Field(max_length=12)]

    @model_validator(mode="after")
    def references(self):
        unique([s.key for s in self.subjects])
        unique([f.key for f in self.facts])
        subjects = {s.key: s for s in self.subjects}
        keys = {f.key for f in self.facts}
        for subject in self.subjects:
            unique(subject.document_keys)
        for fact in self.facts:
            if fact.subject_key not in subjects or not set(fact.document_keys) <= set(subjects[fact.subject_key].document_keys):
                raise ValueError("Invalid candidate scope")
            if any(c.document_key not in fact.document_keys for c in fact.citations):
                raise ValueError("Citation outside candidate scope")
        for text in (*self.summary, *self.answer, *self.actions):
            unique(text.fact_keys)
            if not set(text.fact_keys) <= keys:
                raise ValueError("Invalid candidate text reference")
        return self

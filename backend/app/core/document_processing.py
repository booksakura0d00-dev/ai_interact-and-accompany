"""Pure document ingestion and cross-object validation. No session, network or I/O."""
import re
from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID, uuid4
from pydantic import ValidationError
from app.core.errors import AppError
from app.schemas.document import (
    Document, DocumentInput, DocumentParagraph, DocumentRef, DocumentSnapshot,
    Evidence, ProvidedText, SourceMetadata, SourceVerification, SnapshotView,
    RevisionRelation, UnderstandingResult, DocumentDisplay,
)


def invalid_evidence():
    return AppError("DOCUMENT_EVIDENCE_INVALID", "资料引用未通过校验，请重新尝试。", 502, True)


def split_paragraphs(raw_text: str) -> tuple[DocumentParagraph, ...]:
    """Preserve every code point; CRLF are gaps, never silently normalize the text."""
    return tuple(DocumentParagraph(paragraph_id=f"p{i:02}", text=m.group(),
                                   start_char=m.start(), end_char=m.end())
                 for i, m in enumerate((m for m in re.finditer(r"[^\r\n]+", raw_text) if m.group().strip()), 1))


def ingest_document(data: DocumentInput, *, document_id: UUID | None = None,
                    known_documents: tuple[Document, ...] = ()) -> Document:
    data = DocumentInput.model_validate(data.model_dump())
    known = tuple(Document.model_validate(d.model_dump()) for d in known_documents)
    relations = []
    for relation in data.revision_inputs:
        matches = [d for d in known if d.source.source_id == relation.replaces_source_id
                   and (relation.replaces_source_version is None or d.source.source_version == relation.replaces_source_version)]
        if len(matches) != 1:
            raise AppError("DOCUMENT_REVISION_UNRESOLVED", "无法唯一对应被修订的原文版本。", 422)
        relations.append(RevisionRelation(replaces=matches[0].ref, fields=relation.fields, status=relation.status,
                                          basis_quote=relation.basis_quote, checked_at=relation.checked_at, note=relation.note))
    return Document(document_id=document_id or uuid4(), version=uuid4(), title=data.title,
                    title_is_generated=data.title_is_generated, raw_text=data.raw_text,
                    content_sha256=sha256(data.raw_text.encode("utf-8")).hexdigest(),
                    paragraphs=data.paragraphs if data.paragraphs is not None else split_paragraphs(data.raw_text),
                    source=data.source, retrieved_at=data.retrieved_at, completeness=data.completeness,
                    revision_relations=tuple(relations))


def ingest_provided(data: ProvidedText) -> Document:
    data = ProvidedText.model_validate(data.model_dump())
    source = SourceMetadata(origin="user_provided", source_id=f"pasted:{uuid4()}", source_version=None,
                            publisher=None, url=data.url, published_at=None, published_date=None,
                            text_acquisition="pasted", is_mock=False,
                            verification=SourceVerification(status="unverified", checked_at=None, method=None, note=None))
    return ingest_document(DocumentInput(source=source, title=data.title or "用户提供的资料",
                                         title_is_generated=data.title is None, raw_text=data.text, paragraphs=None,
                                         retrieved_at=datetime.now(timezone.utc), completeness=data.completeness,
                                         revision_inputs=()))


def make_snapshot(documents: tuple[Document, ...], *, session_id: UUID, failures=()) -> SnapshotView:
    """Explicit immutable bundle only; does not create or mutate SessionStore state."""
    snapshot = DocumentSnapshot(snapshot_id=uuid4(), session_id=session_id,
                                document_refs=tuple(d.ref for d in documents), created_at=datetime.now(timezone.utc))
    return SnapshotView(snapshot=snapshot, documents=documents, failures=tuple(failures))


def resolve_ref(ref: DocumentRef, documents: tuple[Document, ...]) -> Document:
    matches = [d for d in documents if d.ref == ref]
    if len(matches) != 1:
        raise invalid_evidence()
    return matches[0]


def locate_evidence(document: Document, paragraph_id: str, quote: str, start_char: int | None = None) -> Evidence:
    """Only the backend allocates the evidence ID. Duplicate quotes require an offset."""
    paragraphs = [p for p in document.paragraphs if p.paragraph_id == paragraph_id]
    if len(paragraphs) != 1 or not quote:
        raise invalid_evidence()
    p = paragraphs[0]
    if start_char is None:
        offsets = [p.start_char + m.start() for m in re.finditer(f"(?={re.escape(quote)})", p.text)]
        if len(offsets) != 1:
            raise invalid_evidence()
        start_char = offsets[0]
    try:
        evidence = Evidence(evidence_id=uuid4(), document_ref=document.ref, paragraph_id=paragraph_id,
                            start_char=start_char, end_char=start_char + len(quote), quote=quote)
        validate_evidence(evidence, document)
        return evidence
    except (ValidationError, TypeError):
        raise invalid_evidence() from None


def validate_evidence(evidence: Evidence, document: Document) -> None:
    if evidence.document_ref != document.ref:
        raise invalid_evidence()
    p = next((p for p in document.paragraphs if p.paragraph_id == evidence.paragraph_id), None)
    if p is None or not p.start_char <= evidence.start_char < evidence.end_char <= p.end_char:
        raise invalid_evidence()
    if document.raw_text[evidence.start_char:evidence.end_char] != evidence.quote:
        raise invalid_evidence()


def display(document: Document) -> DocumentDisplay:
    return DocumentDisplay(document_ref=document.ref, title=document.title, title_is_generated=document.title_is_generated,
                           source=document.source, retrieved_at=document.retrieved_at, completeness=document.completeness)


def validate_result(result: UnderstandingResult, view: SnapshotView) -> UnderstandingResult:
    """Revalidate even model_construct/model_copy-created objects at the trust boundary."""
    try:
        view = SnapshotView.model_validate(view.model_dump())
        result = UnderstandingResult.model_validate(result.model_dump())
        if result.snapshot_id != view.snapshot.snapshot_id or not set(result.selected_documents) <= set(view.snapshot.document_refs):
            raise invalid_evidence()
        for source in result.sources:
            if source != display(resolve_ref(source.document_ref, view.documents)):
                raise invalid_evidence()
        for evidence in result.evidence:
            validate_evidence(evidence, resolve_ref(evidence.document_ref, view.documents))
        if view.failures and not any(i.kind == "source_warning" for i in result.issues):
            raise invalid_evidence()
        return result
    except ValidationError:
        raise invalid_evidence() from None

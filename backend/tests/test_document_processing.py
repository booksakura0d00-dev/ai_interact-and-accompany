import asyncio
from uuid import uuid4
import pytest
from pydantic import ValidationError
from app.core.errors import AppError
from app.core.document_processing import *
from app.core.information_understanding import InformationUnderstandingService
from app.core.llm.mock import MockLLM
from app.schemas.document import *
from document_fixtures import document, view


def test_chinese_emoji_crlf_offsets_and_no_normalization():
    raw = "  通知😀\r\n\r\n地点：二楼\r\n"
    doc = document(raw)
    assert doc.raw_text == raw
    assert doc.paragraphs[0].start_char == 0 and doc.paragraphs[1].start_char == 9
    e = locate_evidence(doc, "p01", "😀")
    assert e.start_char == 4 and e.end_char == 5
    assert doc.raw_text[e.start_char:e.end_char] == "😀"


def test_repeated_quote_requires_disambiguation():
    doc = document("地点A，地点A。")
    with pytest.raises(AppError): locate_evidence(doc, "p01", "地点A")
    assert locate_evidence(doc, "p01", "地点A", 4).start_char == 4


@pytest.mark.parametrize("paragraph,quote,start", [("no-such", "地点A", 0), ("p01", "伪造", 0),
    ("p01", "地点A", 1), ("p01", "地点A", -1), ("p01", "地点A", True)])
def test_invalid_evidence(paragraph, quote, start):
    with pytest.raises(AppError): locate_evidence(document("地点A。"), paragraph, quote, start)


def test_forged_version_hash_and_cross_paragraph_reference():
    doc = document("地点A。\n地点B。")
    e = locate_evidence(doc, "p01", "地点A")
    for changed in [e.model_copy(update={"document_ref": doc.ref.model_copy(update={"version": uuid4()})}),
                    e.model_copy(update={"document_ref": doc.ref.model_copy(update={"content_sha256": "0" * 64})}),
                    e.model_copy(update={"paragraph_id": "p02"})]:
        with pytest.raises(AppError): validate_evidence(changed, doc)


def test_uncovered_text_and_overlapping_paragraphs_rejected():
    doc = document("第一段\n第二段")
    data = doc.model_dump()
    data["paragraphs"] = data["paragraphs"][:1]
    with pytest.raises(ValidationError): Document.model_validate(data)


@pytest.mark.parametrize("complete,expected", [("full", "missing"), ("excerpt", "unknown"), ("unknown", "unknown")])
def test_missing_unknown_boundary(complete, expected):
    bundle = view(document("【模拟资料】阅读交流活动，地点尚未说明。", completeness=complete))
    out = asyncio.run(InformationUnderstandingService(MockLLM()).understand(bundle,
        selected_documents=bundle.snapshot.document_refs, operation="ask", question="在哪里？"))
    assert next(f for f in out.important_facts if f.category == "location").state == expected


def test_partial_failure_warning_and_immutable_bundle():
    failure = SourceFailure(source_id="unread", title="未读取资料", url=None, is_mock=True,
                            error=FrozenErrorDetail(code="UNAVAILABLE", message="模拟不可用"))
    doc = document("【模拟资料】地点未写明。")
    old = view(doc, (failure,))
    new = view(doc)
    service = InformationUnderstandingService(MockLLM())
    result = asyncio.run(service.understand(old, selected_documents=old.snapshot.document_refs, operation="ask", question="在哪里？"))
    assert any(i.kind == "source_warning" for i in result.issues)
    assert old.failures == (failure,) and new.failures == () and new.snapshot.snapshot_id != old.snapshot.snapshot_id
    missing = next(f for f in result.important_facts if f.state == "missing")
    assert missing.scope_document_refs == (doc.ref,)

from datetime import datetime, timezone
from uuid import uuid4
from app.core.document_processing import ingest_document, make_snapshot
from app.schemas.document import DocumentInput, SourceMetadata, SourceVerification


def document(text="【模拟资料】阅读活动定于2026年12月10日09:00在星灯社区二楼举行。", completeness="full", **overrides):
    source = SourceMetadata(origin="mock", source_id="test:notice", source_version="1", publisher="虚构发布方",
        url=None, published_at=None, published_date=None, text_acquisition="synthetic", is_mock=True,
        verification=SourceVerification(status="mock_only", checked_at=None, method=None, note="模拟资料"))
    values = dict(source=source, title="模拟阅读通知", title_is_generated=False, raw_text=text, paragraphs=None,
                  retrieved_at=datetime.now(timezone.utc), completeness=completeness, revision_inputs=())
    return ingest_document(DocumentInput(**{**values, **overrides}))


def view(doc=None, failures=()):
    return make_snapshot((doc or document(),), session_id=uuid4(), failures=failures)

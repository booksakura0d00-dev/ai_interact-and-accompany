"""Person 1 injection boundary. Does not change Person 3's existing knowledge module."""
from datetime import datetime, timezone
from typing import Protocol
from app.schemas.knowledge import KnowledgeQuery
from app.schemas.document import DocumentFetchResult, DocumentInput, SourceMetadata, SourceVerification


class DocumentKnowledgeService(Protocol):
    async def fetch_documents(self, request: KnowledgeQuery) -> DocumentFetchResult: ...


DEMO_TITLE = "【模拟资料】星灯社区阅读会"
DEMO_TEXT = (
    "【模拟资料，非真实通知】阅读活动定于2026年12月10日09:00在星灯社区二楼举行。\n"
    "活动面向本社区60周岁及以上居民。活动免费。\n"
    "请到一楼服务台报名登记。报名截止时间为2026年12月5日17:00。\n"
    "到场请携带居民服务卡和报名回执。"
)
DEMO_SOURCE = SourceMetadata(origin="mock", source_id="local-demo:reading", source_version="1",
    publisher="虚构星灯社区", url=None, published_at=None, published_date=None,
    text_acquisition="synthetic", is_mock=True,
    verification=SourceVerification(status="mock_only", checked_at=None, method=None, note="本地人工模拟资料，非真实社区通知。"))


class MockDocumentKnowledgeService:
    """An explicit local demo, not a fallback for failed real retrieval."""
    async def fetch_documents(self, request: KnowledgeQuery) -> DocumentFetchResult:
        if not any(word in request.query for word in ("模拟", "社区", "阅读")):
            return DocumentFetchResult(status="no_results", documents=(), failures=(), message="本地模拟资料中没有匹配内容，未进行真实检索。")
        doc = DocumentInput(source=DEMO_SOURCE, title=DEMO_TITLE, title_is_generated=False,
            raw_text=DEMO_TEXT,
            paragraphs=None, retrieved_at=datetime.now(timezone.utc), completeness="full", revision_inputs=())
        return DocumentFetchResult(status="ok", documents=(doc,), failures=(), message="仅使用本地模拟资料，未进行真实检索。")

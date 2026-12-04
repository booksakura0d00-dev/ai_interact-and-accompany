"""知识模块契约测试：不联网，全部用假引擎 + 官方响应样例。

覆盖 `docs/interfaces.md` 的「Person 3：知识模块」要求：
真实来源必有链接、无结果不算错误、通道不可用必须抛 AppError 而不能伪装成空结果。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.errors import AppError
from app.integrations.knowledge import build_knowledge_service
from app.integrations.knowledge.config import Settings
from app.integrations.knowledge.providers.curated import CuratedProvider
from app.integrations.knowledge.providers.zhihu_search import ZhihuSearchProvider
from app.integrations.knowledge.zhihu import ZhihuKnowledgeService
from app.schemas.knowledge import KnowledgeQuery

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def run(coro):
    return asyncio.run(coro)


class FakeEngine:
    """返回固定 envelope，并记录调用次数（用来验证缓存/只调一次）。"""

    def __init__(self, payload: dict):
        self.payload = payload
        self.calls: list[tuple[str, int]] = []

    def search(self, query: str, limit: int) -> dict:
        self.calls.append((query, limit))
        return self.payload


def source_item(
    title: str = "异地就医备案怎么办理？",
    url: str = "https://www.zhihu.com/question/1001/answer/2001?utm_medium=openapi_platform&utm_source=fixture",
    snippet: str = "先在“国家医保服务平台”APP 上办理异地就医备案，备案成功后可直接结算。",
    publisher: str = "医保小助手",
    source_type: str = "zhihu_search",
) -> dict:
    return {
        "title": title,
        "url": url,
        "snippet": snippet,
        "publisher": publisher,
        "source_type": source_type,
        "published_at": "2026-01-01",
    }


def ok_payload(results: list[dict], *, provider_kind: str = "zhihu", mode: str = "zhihu_search", notices=()) -> dict:
    return {
        "ok": True,
        "query": "q",
        "mode": mode,
        "provider_kind": provider_kind,
        "degraded": provider_kind == "curated",
        "results": results,
        "count": len(results),
        "no_results": not results,
        "summary": None,
        "risk": {"level": "none", "categories": [], "notice": ""},
        "coverage": {"domain_count": 1, "domains": ["www.zhihu.com"], "multi_source": False},
        "evidence": {"provider": mode, "missing": []},
        "notices": list(notices),
        "cache_hit": False,
        "elapsed_ms": 3,
        "retrieved_at": "2026-12-04T20:00:00+08:00",
    }


def failed_payload(code: str) -> dict:
    return {
        "ok": False,
        "query": "q",
        "error": {"code": code, "message": "内部消息不对外", "hint": "hint", "retryable": True, "http_status": 502},
        "notices": ["hint"],
    }


def test_success_maps_real_sources_with_tracking_url():
    service = ZhihuKnowledgeService(FakeEngine(ok_payload([source_item()])), Settings())
    result = run(service.search(KnowledgeQuery(query="异地就医备案怎么办理", limit=3)))

    assert result.is_mock is False
    assert len(result.results) == 1
    source = result.results[0]
    assert str(source.url).startswith("https://www.zhihu.com/question/1001/answer/2001")
    assert "utm_medium=openapi_platform" in str(source.url)
    assert source.source_name.startswith("知乎站内")
    assert source.title and source.snippet
    assert result.message is None


def test_empty_results_is_not_an_error():
    payload = ok_payload([], notices=["没有找到和这个问题相关的内容。可以换个说法再问一次；我不会编造来源。"])
    service = ZhihuKnowledgeService(FakeEngine(payload), Settings())
    result = run(service.search(KnowledgeQuery(query="完全不存在的冷门问题", limit=3)))

    assert result.results == []
    assert result.message and "没有找到" in result.message


def test_fallback_results_are_labelled_as_demo_material():
    item = source_item(
        title="血压高不用愁 官方食养指南教你一日三餐稳压",
        url="https://www.beijing.gov.cn/fuwu/bmfw/sy/jrts/202611/t20261106_4934916.html",
        publisher="北京市卫生健康委员会",
        source_type="curated_demo",
    )
    payload = ok_payload(
        [item],
        provider_kind="curated",
        mode="curated_demo",
        notices=["本次结果来自团队整理的演示资料（链接已人工核验），不是实时知乎检索结果。"],
    )
    service = ZhihuKnowledgeService(FakeEngine(payload), Settings())
    result = run(service.search(KnowledgeQuery(query="高血压老人吃什么", limit=3)))

    assert result.is_mock is False  # 资料真实可核查，只是非实时知乎结果
    assert result.results[0].source_name.startswith("演示资料")
    assert result.message and "演示资料" in result.message


def test_curated_results_can_be_marked_mock_when_team_prefers():
    item = source_item(url="https://www.gov.cn/zhengce/zhengceku/2020-05/22/content_5513897.htm", source_type="curated_demo")
    payload = ok_payload([item], provider_kind="curated", mode="curated_demo")
    service = ZhihuKnowledgeService(FakeEngine(payload), Settings(curated_marks_mock=True))
    assert run(service.search(KnowledgeQuery(query="预约挂号", limit=3))).is_mock is True


def test_source_without_url_is_dropped():
    good = source_item()
    bad = source_item(title="没有链接的结果", url="", snippet="这段摘要没有对应链接。")
    service = ZhihuKnowledgeService(FakeEngine(ok_payload([bad, good])), Settings())
    result = run(service.search(KnowledgeQuery(query="医保", limit=3)))

    assert len(result.results) == 1
    assert result.results[0].title == good["title"]


@pytest.mark.parametrize(
    ("engine_code", "expected_code", "expected_status", "expected_retryable"),
    [
        ("AUTH_FAILED", "KNOWLEDGE_UNAVAILABLE", 503, False),
        ("UPSTREAM_TIMEOUT", "KNOWLEDGE_TIMEOUT", 504, True),
        ("NETWORK_ERROR", "KNOWLEDGE_UNAVAILABLE", 503, True),
        ("QUOTA_EXHAUSTED", "KNOWLEDGE_UNAVAILABLE", 503, False),
    ],
)
def test_unavailable_upstream_raises_app_error(engine_code, expected_code, expected_status, expected_retryable):
    service = ZhihuKnowledgeService(FakeEngine(failed_payload(engine_code)), Settings())
    with pytest.raises(AppError) as excinfo:
        run(service.search(KnowledgeQuery(query="医保", limit=3)))

    error = excinfo.value
    assert error.code == expected_code
    assert error.status_code == expected_status
    assert error.retryable is expected_retryable
    # 不能把上游正文或内部消息透出去
    assert "内部消息不对外" not in error.message


def test_limit_is_respected():
    items = [source_item(title=f"结果 {index}") for index in range(5)]
    service = ZhihuKnowledgeService(FakeEngine(ok_payload(items)), Settings())
    assert len(run(service.search(KnowledgeQuery(query="医保", limit=3))).results) == 3


def test_query_length_is_enforced_by_contract():
    with pytest.raises(ValidationError):
        KnowledgeQuery(query="   ")
    with pytest.raises(ValidationError):
        KnowledgeQuery(query="医" * 2001)
    with pytest.raises(ValidationError):
        KnowledgeQuery(query="医保", limit=11)


def test_zhihu_response_fixture_is_parsed():
    raw = (FIXTURES / "knowledge_zhihu_search.json").read_bytes()
    settings = Settings(access_secret="unit-test-secret")
    provider = ZhihuSearchProvider(settings, opener=lambda url, headers, timeout: raw)

    page = provider.search("异地就医备案", 5)
    assert len(page.sources) == 2
    first = page.sources[0]
    assert "utm_medium=openapi_platform" in first.url
    assert "<em>" not in first.snippet
    assert first.publisher == "医保小助手"


def test_curated_dataset_is_complete_and_verifiable():
    sources = CuratedProvider(Settings()).load()
    assert len(sources) >= 13
    urls = set()
    for source in sources:
        assert source.title and source.publisher and len(source.snippet) >= 20
        assert source.url.startswith("http")
        assert source.url not in urls
        urls.add(source.url)
        verification = source.extra.get("verification") or {}
        assert verification.get("http_status") == 200
        assert verification.get("snippet_matched") is True


def test_build_knowledge_service_returns_protocol_implementation():
    service = build_knowledge_service()
    assert hasattr(service, "search")
    assert isinstance(service, ZhihuKnowledgeService)

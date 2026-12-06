"""Offline checks for the curated device guides and the answer boundary."""
import json
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.core.llm.provider import OpenAICompatibleLLM
from app.integrations.knowledge import build_knowledge_service
from app.integrations.knowledge.config import Settings as KnowledgeSettings
from app.integrations.knowledge.service import KnowledgeService
from app.main import create_app


@pytest.fixture
def knowledge():
    return KnowledgeService(KnowledgeSettings(mode="curated", cache_ttl_s=0))


@pytest.mark.parametrize(("question", "source", "scope"), [
    ("华为鸿蒙 4.2 手机字体怎么调大", "curated-huawei-font", "HarmonyOS 2.0"),
    ("安卓如何开启 TalkBack 屏幕朗读", "curated-android-talkback", "Android"),
    ("苹果手机字体怎么调大", "curated-apple-font", "iPhone"),
    ("安卓手机通话音量怎么调", "curated-android-volume", "Android"),
    ("华为 HarmonyOS 7 手机怎么调音量", "curated-huawei-volume", "HarmonyOS 7"),
    ("iOS 27 iPhone 如何开启屏幕朗读", "curated-apple-speak-screen", "iOS 27"),
    ("iPhone 怎么连无线网", "curated-apple-wifi", "iPhone"),
    ("屏幕共享诈骗要验证码怎么办", "curated-fujian-screen-share-scam", "公开反诈提醒"),
    ("泉州鲤城金龙街道怎么查询社区活动通知", "curated-jinlong-community-notices", "历史记录"),
])
def test_curated_returns_specific_official_source(knowledge, question, source, scope):
    result = knowledge.search(question)
    best = result["results"][0]
    assert best["id"] == source
    assert best["url"].startswith("https://") and scope in best["snippet"]
    assert best["source_type"] == "curated_demo"
    assert result["provider_kind"] == "curated" and result["degraded"] is False


def test_local_coverages_keep_source_numbers_and_respect_device_version(knowledge):
    android = knowledge.search("安卓手机如何开启字体放大和屏幕朗读")
    assert {item["id"] for item in android["results"]} == {"curated-android-font", "curated-android-talkback"}
    assert android["missing_topics"] == []
    for excerpt in android["partial_excerpts"]:
        assert excerpt["text"] == android["results"][excerpt["source_index"] - 1]["snippet"]
    huawei = knowledge.search("华为 HarmonyOS 4.2 如何开启字体放大和屏幕朗读")
    assert [item["id"] for item in huawei["results"]] == ["curated-huawei-font"]
    assert huawei["missing_topics"] == ["屏幕朗读"]
    assert "未覆盖屏幕朗读" in " ".join(huawei["notices"])


def test_local_lookup_does_not_return_archive_as_live_schedule_or_wrong_device(knowledge):
    scheduled = knowledge.search("查询社区活动通知")
    assert scheduled["ok"] and scheduled["no_results"]
    current = knowledge.search("鲤城金龙街道社区活动通知什么时候举办")
    assert current["ok"] and current["no_results"]
    missing = knowledge.search("华为 HarmonyOS 7 如何开启屏幕朗读")
    assert missing["ok"] and missing["no_results"]
    apple = knowledge.search("iOS 26 iPhone 如何开启屏幕朗读")
    assert all("初次设置" not in source["snippet"] for source in apple["results"])
    unknown = knowledge.search("那个设置在哪里")
    assert unknown["ok"] and unknown["no_results"]


def test_explicit_zhihu_no_key_returns_error_instead_of_curated():
    config = KnowledgeSettings(mode="zhihu")
    assert config.max_retries == 0
    result = KnowledgeService(config).search("安卓字体大小")
    assert not result["ok"] and not result.get("results")
    assert result["error"]["code"] == "NOT_CONFIGURED"


@pytest.mark.parametrize("invalid_answer", [False, True])
def test_text_intent_to_grounded_answer_and_idempotent_replay(knowledge, invalid_answer):
    question = "华为 HarmonyOS 4.2 如何开启字体放大和屏幕朗读"
    calls = []
    def model_completion(request):
        body = json.loads(request.content)
        data = json.loads(body["messages"][-1]["content"])
        calls.append(data)
        if "history" in data:
            content = json.dumps({"category": "knowledge", "summary": "调整手机无障碍功能",
                                  "confidence": .98, "query": question})
        else:
            assert data["missing_topics"] == ["屏幕朗读"]
            assert body["response_format"] == {"type": "json_object"}
            assert len(data["steps"]) == 1 and "HarmonyOS" in data["steps"][0]["excerpt"]
            assert data["steps"][0]["url"] == "https://consumer.huawei.com/cn/support/content/zh-cn15920188/"
            content = '{"step_ids":[1],"answer":"进入虚构的自动朗读设置"}' if invalid_answer else '{"step_ids":[1]}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    config = Settings(llm_mode="openai_compatible", llm_model="offline-fixture", llm_api_key=uuid4().hex, llm_json_mode=True)
    llm = OpenAICompatibleLLM(config, httpx.MockTransport(model_completion))
    app = create_app(config, llm=llm, knowledge=build_knowledge_service(knowledge))
    with TestClient(app) as client:
        headers = {"Idempotency-Key": str(uuid4())}
        first = client.post("/api/v1/chat", json={"text": question}, headers=headers)
        again = client.post("/api/v1/chat", json={"text": question}, headers=headers)
    assert first.status_code == again.status_code == 200
    assert again.json() == first.json()
    assert len(calls) == 2
    result = first.json()
    assert result["session_id"] and result["sources"][0]["is_mock"] is False and result["is_mock"] is False
    assert "屏幕朗读的可靠操作步骤" in result["message"]
    assert "虚构" not in result["message"] and "TalkBack" not in result["message"]
    assert "来源 1" in result["message"] and "HarmonyOS" in result["message"]
    assert any("暂不可用" in warning for warning in result["warnings"]) == invalid_answer


def test_curated_guides_warn_when_the_same_scope_has_different_instructions(knowledge, monkeypatch):
    provider = knowledge.primary
    original = next(source for source in provider.load() if source.id == "curated-huawei-font")
    alternative = replace(original, id="fixture-alternative",
                          snippet="同一适用范围的离线测试说明。",
                          url="https://fixture.test/instructions")
    monkeypatch.setattr(provider, "load", lambda: [original, alternative])
    result = knowledge.search("华为 HarmonyOS 4.2 调大字体")
    assert len(result["results"]) == 2
    assert any("同一适用范围有不同操作说明" in note for note in result["notices"])


def test_curated_guidance_simplifies_then_asks_about_the_current_screen(knowledge):
    app = create_app(Settings(llm_mode="mock"), knowledge=build_knowledge_service(knowledge))
    with TestClient(app) as client:
        first = client.post("/api/v1/chat", json={"text": "华为 HarmonyOS 4.2 怎么调大手机字体"}).json()
        turn = client.post("/api/v1/chat", json={
            "text": "我年纪大了，你能说得再简单一点吗？", "session_id": first["session_id"],
        }).json()
        blocked = client.post("/api/v1/chat", json={
            "text": "如果我找不到这个功能怎么办？", "session_id": first["session_id"],
        }).json()
    assert turn["session_id"] == blocked["session_id"] == first["session_id"]
    assert "先做一步" in turn["message"] and "显示和亮度" in turn["message"]
    assert "拖动滑块" not in turn["message"] and turn["sources"][0]["url"] == first["sources"][0]["url"]
    assert "屏幕上认得的一个词" in blocked["message"] and "华为手机" in blocked["message"]

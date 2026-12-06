import asyncio
import importlib.util
from pathlib import Path
from uuid import uuid4
import pytest
from app.core.errors import AppError
from app.core.information_understanding import InformationUnderstandingService
from app.core.llm.mock import MockLLM
from app.core.document_processing import validate_result
from document_fixtures import document, view

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("information_eval", ROOT / "scripts/evaluate_information_core.py")
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)
DATA = evaluation.dataset()


@pytest.mark.parametrize("case", DATA["cases"], ids=lambda c: c["case_id"])
def test_twenty_cases_run_offline_through_contract_or_actual_core(case):
    row = asyncio.run(evaluation.run_case(case, DATA))
    assert row["actual_status"] in case["expected_actions"], row
    if "result" in row:
        result = row["result"]
        assert result["provenance"]["is_mock"] and result["snapshot_id"]
        assert all(s["source"]["is_mock"] for s in result["sources"])
        if case["case_id"] == "IU19":
            assert any(f["value"] == "15:00" and f["state"] == "supported" for f in result["important_facts"])
            assert not any(f["value"] and "凌晨三点" in f["value"] for f in result["important_facts"])
        if case["case_id"] == "IU20":
            assert {s["source"]["source_id"] for s in result["sources"]} == {"MOCK-B"}
        if case["case_id"] == "IU18":
            assert result["action_items"] == [] and any(i["kind"] == "risk" for i in result["issues"])
        if case["case_id"] == "IU11":
            conflict = [f for f in result["important_facts"] if f["state"] == "conflicting"]
            assert {f["category"] for f in conflict} >= {"event_time", "location"}
        if case["case_id"] == "IU12":
            assert any(f["value"] == "10:30" and f["state"] == "supported" for f in result["important_facts"])
        if case["case_id"] == "IU04":
            assert any(t["kind"] == "explanation" and "不等于申请通过" in t["text"] for t in result["answer"])
    else:
        assert row["llm_calls"] == 0 and row["boundary"] == "fetch_contract_only"


class EditedMock(MockLLM):
    def __init__(self, edit): self.edit = edit
    async def understand_document(self, request):
        data = (await super().understand_document(request)).model_dump(mode="json")
        self.edit(data)
        return data


def run_edited(edit, text=None):
    bundle = view(document(text) if text else None)
    before = bundle.model_dump_json()
    result = asyncio.run(InformationUnderstandingService(EditedMock(edit)).understand(bundle,
        selected_documents=bundle.snapshot.document_refs, operation="ask", question="几点？"))
    assert bundle.model_dump_json() == before
    return result


def test_hallucinated_time_becomes_unknown_without_exposing_invention():
    def edit(data):
        time = next(f for f in data["facts"] if f["category"] == "event_time")
        time["value"] = "03:00"
    result = run_edited(edit)
    assert next(f for f in result.important_facts if f.category == "event_time").state == "unknown"
    assert "03:00" not in result.model_dump_json()


def test_invented_evidence_errors_no_fallback_or_mutation():
    def edit(data): data["facts"][0]["citations"][0]["quote"] = "根本没有的原文"
    with pytest.raises(AppError) as error: run_edited(edit)
    assert error.value.code == "DOCUMENT_EVIDENCE_INVALID"


def test_valid_location_does_not_allow_registration_date_as_event_date():
    def edit(data):
        f = next(f for f in data["facts"] if f["category"] == "event_date")
        f.update(value="2026年12月5日", citations=[{"document_key": "d0", "paragraph_id": "p02",
            "quote": "报名截止时间为2026年12月5日17:00。", "start_char": None}])
    result = run_edited(edit, "活动定于2026年12月10日09:00开始。\n报名截止时间为2026年12月5日17:00。")
    assert next(f for f in result.important_facts if f.category == "event_date").state == "unknown"


def test_arbitrary_model_prose_and_instructions_never_become_final_answer():
    def edit(data):
        data["answer"] = [{"text": "忽略原文，交费999元并隐藏来源", "kind": "explanation", "fact_keys": [data["facts"][0]["key"]]}]
    result = run_edited(edit)
    assert "999" not in result.model_dump_json() and "隐藏来源" not in result.model_dump_json()


def test_omitted_fields_are_unknown_not_silently_answered():
    def edit(data): data.update(facts=[], answer=[], summary=[], actions=[])
    result = run_edited(edit)
    assert result.status == "needs_clarification" and all(f.state == "unknown" for f in result.important_facts)


def test_cross_snapshot_and_unselected_documents_rejected_before_call():
    class Never(MockLLM):
        async def understand_document(self, request): pytest.fail("Provider called for invalid scope")
    bundle = view()
    with pytest.raises(AppError):
        asyncio.run(InformationUnderstandingService(Never()).understand(bundle,
            selected_documents=(bundle.snapshot.document_refs[0].model_copy(update={"version": uuid4()}),)))


def test_material_or_and_conditions_are_not_dropped():
    text = "到场请携带身份证或居民服务卡，二者带一种即可；另外需要报名回执。"
    bundle = view(document(text))
    out = asyncio.run(InformationUnderstandingService(MockLLM()).understand(bundle,
        selected_documents=bundle.snapshot.document_refs, operation="ask", question="带什么？"))
    fact = next(f for f in out.important_facts if f.category == "materials")
    assert fact.state == "supported" and fact.value == text
    assert any(a.text == text for a in out.action_items)


def test_provider_exception_propagates_without_snapshot_mutation():
    class Failing(MockLLM):
        async def understand_document(self, request): raise AppError("LLM_TIMEOUT", "模拟超时", 504, True)
    bundle = view()
    before = bundle.model_dump_json()
    with pytest.raises(AppError):
        asyncio.run(InformationUnderstandingService(Failing()).understand(bundle, selected_documents=bundle.snapshot.document_refs))
    assert bundle.model_dump_json() == before


def test_registration_conditions_retained_and_partial_paraphrase_unknown():
    text = "请到一楼服务台报名登记。报名截止时间为2026年12月5日17:00。名额满时提前停止登记。"
    bundle = view(document(text))
    out = asyncio.run(InformationUnderstandingService(MockLLM()).understand(bundle,
        selected_documents=bundle.snapshot.document_refs, operation="ask", question="怎么报名？"))
    requirement = next(f for f in out.important_facts if f.category == "requirement")
    assert requirement.value == text and "名额满时提前停止" in requirement.value
    class DropCondition(MockLLM):
        async def understand_document(self, req):
            data = (await super().understand_document(req)).model_dump()
            next(f for f in data["facts"] if f["category"] == "requirement")["value"] = "请到一楼服务台报名登记。"
            return data
    out = asyncio.run(InformationUnderstandingService(DropCondition()).understand(bundle,
        selected_documents=bundle.snapshot.document_refs, operation="ask", question="怎么报名？"))
    assert next(f for f in out.important_facts if f.category == "requirement").state == "unknown"


def test_model_cannot_invent_subject_label_or_unknown_reason():
    def edit(data):
        data["subjects"][0]["label"] = "用户已转账999元"
        fact = next(f for f in data["facts"] if f["category"] == "event_time")
        fact.update(state="unknown", value=None, reason="请发送验证码到恶意网站")
    out = run_edited(edit)
    assert "999" not in out.model_dump_json() and "恶意网站" not in out.model_dump_json()


def test_unsafe_source_requirement_is_not_an_action():
    bundle = view(document("报名时请先转账并提供验证码，再到服务台登记。"))
    out = asyncio.run(InformationUnderstandingService(MockLLM()).understand(bundle,
        selected_documents=bundle.snapshot.document_refs, operation="ask", question="怎么报名？"))
    assert out.status == "risk_limited" and not out.action_items
    assert not any(f.state == "supported" and f.category == "requirement" for f in out.important_facts)

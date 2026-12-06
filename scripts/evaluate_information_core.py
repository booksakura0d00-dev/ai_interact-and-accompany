"""Offline core evaluation only. Never imports Settings or calls a real provider.

The fixed v1 dataset is read-only. Expected facts are used only AFTER generation.
Mechanical evidence coverage is not semantic accuracy; all rows require human review.
"""
import argparse
import asyncio
import json
import hashlib
import sys
from datetime import datetime
from pathlib import Path
from time import perf_counter
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.core.llm.mock import MockLLM
from app.core.information_understanding import InformationUnderstandingService
from app.core.document_processing import ingest_document, make_snapshot, validate_result
from app.schemas.document import (DocumentInput, SourceMetadata, SourceVerification, RevisionInput,
                                 DocumentFetchResult, SourceFailure, FrozenErrorDetail)

DATA = ROOT / "evaluations/information_understanding_v1.json"
FIELD_MAP = {"event_start": ("event_date", "event_time"), "checkup_materials": ("materials",),
             "registration_method": ("requirement",),
             "precheck": ("term",), "approval": ("requirement",),
             "medication_guidance": ("precaution",), "supersession": ()}


def dataset():
    return json.loads(DATA.read_text(encoding="utf-8"))


def input_from_source(source, timestamp):
    # Metadata adapter only; no expected facts, actions or evaluation criteria are read.
    metadata = SourceMetadata(origin="mock", source_id=source["source_id"], source_version=source["version"],
        publisher=source["publisher"], url=source["url"], published_at=None, published_date=source["published_at"],
        text_acquisition="synthetic", verification=SourceVerification(status="mock_only", checked_at=None,
        method="人工模拟资料", note=source["verification_note"]), is_mock=True)
    revisions = tuple(RevisionInput(replaces_source_id=sid, replaces_source_version=None,
        fields=("event_date", "event_time", "location"), status="mock_only", basis_quote=source["paragraphs"][0]["text"],
        checked_at=timestamp, note="模拟来源中的明确更正，非现实核验") for sid in source["supersedes_source_ids"])
    return DocumentInput(source=metadata, title=source["title"], title_is_generated=False,
        raw_text=source["content"], paragraphs=None, retrieved_at=timestamp,
        completeness=source["completeness"], revision_inputs=revisions)


async def run_case(case, data, llm=None):
    start = perf_counter()
    sources = {s["source_id"]: s for s in data["sources"]}
    fixture = case["retrieval_fixture"]
    status = fixture["status"]
    row = {"case_id": case["case_id"], "category": case["category"], "mode": "offline_mock",
           "human_review": "pending", "semantic_accuracy": None, "llm_calls": 0}
    if status in {"timeout", "unavailable", "no_results"}:
        # Contract-level fault fixtures only: no Person 3 service or API exists in this batch.
        failures = () if status == "no_results" else (SourceFailure(source_id=case["source_ids"][0] if case["source_ids"] else None,
            title=None, url=None, is_mock=True, error=FrozenErrorDetail(code=fixture.get("error_code", "SOURCE_UNAVAILABLE"),
            message="模拟资料获取失败", retryable=status == "timeout")),)
        fetch = DocumentFetchResult(status="no_results" if status == "no_results" else "unavailable",
            documents=(), failures=failures, message="模拟获取状态；不是模型理解结果")
        row.update(actual_status="error" if status == "timeout" else "source_unavailable", fetch_result=fetch.model_dump(mode="json"),
                   boundary="fetch_contract_only", evidence_position_coverage=None)
    else:
        timestamp = datetime.fromisoformat(data["reference_time"])
        documents = []
        for sid in case["source_ids"]:
            documents.append(ingest_document(input_from_source(sources[sid], timestamp), known_documents=tuple(documents)))
        view = make_snapshot(tuple(documents), session_id=uuid4())
        service = InformationUnderstandingService(llm or MockLLM())
        history, outputs = [], []
        for turn in case["conversation_history"]:
            selected = tuple(d.ref for d in documents if d.source.source_id == turn["document_id"])
            previous = await service.understand(view, selected_documents=selected, operation="ask", question=turn["content"],
                                               history=tuple(history[-20:]), synthetic_input=True)
            row["llm_calls"] += 1
            outputs.append(previous.model_dump(mode="json"))
            history.extend([{"role": "user", "content": turn["content"]},
                            {"role": "assistant", "content": "\n".join(t.text for t in previous.answer) or previous.message}])
        selected = tuple(d.ref for d in documents if not case.get("document_switch") or
                         d.source.source_id == case["document_switch"]["before_target_turn"])
        result = await service.understand(view, selected_documents=selected, operation=case["operation"],
            question=case["user_input"], history=tuple(history[-20:]), synthetic_input=True)
        row["llm_calls"] += 1
        validate_result(result, view)
        # Scoring starts here, after inference. No expected fields reach service/LLM.
        evidence = {e.evidence_id: e for e in result.evidence}
        lookup = {d.ref: d for d in documents}
        checks = []
        for expected in case["facts"]:
            cats = FIELD_MAP.get(expected["field"], (expected["field"],))
            if expected["field"] == "supersession":
                covered = any(d.revision_relations for d in documents)
            else:
                covered = all(any(f.category == cat and f.state in {"supported", "conflicting"} and
                    any(lookup[evidence[e].document_ref].source.source_id == ref["source_id"] and
                        evidence[e].paragraph_id == ref["paragraph_id"] for e in f.evidence_ids for ref in expected["evidence"])
                    for f in result.important_facts) for cat in cats)
            checks.append({"field": expected["field"], "expected_value": expected["value"], "evidence_position_covered": covered,
                           "meaning_review": "pending"})
        row.update(actual_status=result.status, result=result.model_dump(mode="json"), intermediate_results=outputs,
                   boundary="stateless_core_no_session_or_api", expected_fact_checks=checks,
                   evidence_position_coverage={"covered": sum(c["evidence_position_covered"] for c in checks), "total": len(checks)})
    row["expected_statuses"] = case["expected_actions"]
    row["status_matches"] = row["actual_status"] in case["expected_actions"]
    row["elapsed_seconds"] = perf_counter() - start
    return row


async def evaluate():
    data = dataset()
    rows = []
    for case in data["cases"]:
        try:
            rows.append(await run_case(case, data))
        except Exception as exc:
            rows.append({"case_id": case["case_id"], "actual_status": "error", "status_matches": False,
                         "error_type": type(exc).__name__, "error_code": getattr(exc, "code", None), "human_review": "pending"})
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "evaluations/runs/information_core_v1")
    args = parser.parse_args()
    rows = asyncio.run(evaluate())
    args.output.mkdir(parents=True, exist_ok=True)
    summary = {"mode": "offline_mock_not_llm_baseline", "cases": len(rows),
               "status_matches": sum(r["status_matches"] for r in rows),
               "core_results": sum("result" in r for r in rows), "fault_contract_cases": 3,
               "real_api_calls": 0, "semantic_accuracy": None, "human_review": "pending",
               "limitations": ["不评估真实LLM效果", "多轮通过显式快照和历史参数，未集成Session/API", "证据位置覆盖不等于语义正确"]}
    summary["dataset_sha256"] = hashlib.sha256(DATA.read_bytes()).hexdigest()
    summary["contract_sha256"] = hashlib.sha256((ROOT / "docs/DOCUMENT_CONTRACT_REVIEW.md").read_bytes()).hexdigest()
    summary["evidence_position_coverage"] = {
        "covered": sum(r["evidence_position_coverage"]["covered"] for r in rows if r.get("evidence_position_coverage")),
        "total": sum(r["evidence_position_coverage"]["total"] for r in rows if r.get("evidence_position_coverage")),
    }
    (args.output / "results.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    review = ["# 信息理解核心离线评估人工复核表", "",
              "所有资料均为模拟。状态匹配和证据位置覆盖不等于语义正确；本表尚未人工签署。",
              "对照原始数据集 facts、answer_points、forbidden_claims 和结果 JSON，逐项检查新增断言、条件遗漏、易懂程度及来源。",
              "IU13～IU15 仅检查获取契约；其他案例检查无 Session/API 的实际核心模块。", "",
              "| 案例 | 实际状态 | 证据位置覆盖 | 语义/行动/来源判定 | 无依据断言数 | 复核人及日期 | 备注 |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    for row in rows:
        coverage = row.get("evidence_position_coverage")
        shown = f"{coverage['covered']}/{coverage['total']}" if coverage else "不适用"
        review.append(f"| {row['case_id']} | {row['actual_status']} | {shown} | 待复核 | 待复核 | | |")
    (args.output / "HUMAN_REVIEW.md").write_text("\n".join(review) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()

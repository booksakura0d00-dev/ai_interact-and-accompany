"""Offline synthetic SessionStore resource measurements; never loads API credentials.

No absolute performance assertions: deployment budgets require team confirmation.
Timing with tracemalloc enabled intentionally includes profiler overhead.
"""
import argparse
import asyncio
import copy
import ctypes
import gc
import json
import math
import os
import platform
import statistics
import sys
import tracemalloc
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.config import Settings
from app.core.sessions import SessionStore
from app.core.document_context import DocumentContext
from app.core.document_processing import ingest_document, make_snapshot, display, locate_evidence
from app.schemas.document import (DocumentInput, SourceMetadata, SourceVerification, DocumentTurn,
    SourceFailure, FrozenErrorDetail, Subject, ExtractedFact, GroundedText, ActionItem,
    UnderstandingIssue, UnderstandingResult, GenerationProvenance)


def memory():
    if sys.platform == "win32":
        from ctypes import wintypes
        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        counters = Counters(); counters.cb = ctypes.sizeof(counters)
        fn = ctypes.windll.psapi.GetProcessMemoryInfo
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        if not fn(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            raise OSError("Cannot read current-process memory")
        return {"rss_bytes": counters.WorkingSetSize, "process_lifetime_peak_rss_bytes": counters.PeakWorkingSetSize}
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    rss = int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") if sys.platform.startswith("linux") else None
    return {"rss_bytes": rss, "process_lifetime_peak_rss_bytes": peak}


def stats(values):
    ordered = sorted(values)
    return {"samples": len(values), "mean_ms": statistics.mean(values), "p50_ms": statistics.median(values),
            "p95_ms": ordered[max(0, math.ceil(len(values) * .95) - 1)]}


def timed(fn, samples):
    values = []
    for _ in range(samples):
        start = perf_counter(); fn(); values.append((perf_counter() - start) * 1000)
    return stats(values)


def mock_document(index, number, maximum):
    if maximum:
        lines = []
        for i in range(100):
            prefix = f"【模拟资料】会话{index}资料{number}段{i:03}😀"
            width = 120 if i == 99 else 119
            lines.append(prefix + "测" * (width - len(prefix)))
        text = "\n".join(lines)
        assert len(text) == 12000
    else:
        text = f"【模拟资料】第{index}个会话，活动定于2026年12月10日09:00在虚构社区二楼举行。"
    source = SourceMetadata(origin="mock", source_id=f"bench:{index}:{number}", source_version="1", publisher="虚构测试方",
        url=None, published_at=None, published_date=None, text_acquisition="synthetic", is_mock=True,
        verification=SourceVerification(status="mock_only", checked_at=None, method=None, note="离线资源测试"))
    return ingest_document(DocumentInput(source=source, title="模拟性能资料", title_is_generated=False, raw_text=text,
        paragraphs=None, retrieved_at=datetime.now(timezone.utc), completeness="full", revision_inputs=()))


def fill_context(session, index, kind):
    if kind == "empty": return
    maximum = kind in {"one_max", "max"}
    docs = tuple(mock_document(index, i, maximum) for i in range(3 if kind == "max" else 1))
    context = DocumentContext()
    failures = tuple(SourceFailure(source_id=f"unread:{i}", title="模拟失败来源", url=None, is_mock=True,
        error=FrozenErrorDetail(code="MOCK_FAILURE", message="仅用于测试的失败记录")) for i in range(3)) if kind == "max" else ()
    first = make_snapshot(docs, session_id=session.id, failures=failures); context.add(first)
    if kind != "max":
        session.document_context = context
        return
    bundle = make_snapshot(docs, session_id=session.id, failures=failures); context.add(bundle)
    refs = bundle.snapshot.document_refs
    evidence = tuple(locate_evidence(docs[0], p.paragraph_id, p.text[:75], p.start_char) for p in docs[0].paragraphs[:80])
    facts = tuple(ExtractedFact(fact_id=uuid4(), subject_id="subject", category="other", label=f"字段{i}", state="supported",
        value=evidence[2*i].quote, evidence_ids=(evidence[2*i].evidence_id, evidence[2*i+1].evidence_id),
        scope_document_refs=(docs[0].ref,), alternatives=(), reason=None) for i in range(40))
    text = tuple(GroundedText(text=f.value, kind="source_statement", fact_ids=(f.fact_id,), issue_ids=()) for f in facts[:8])
    actions = tuple(ActionItem(action_id=uuid4(), text=f.value, kind="source_requirement", fact_ids=(f.fact_id,), issue_ids=()) for f in facts[:12])
    issues = tuple(UnderstandingIssue(issue_id=uuid4(), kind="source_warning", message="模拟来源范围提醒", fact_ids=(),
        document_refs=refs, question=None, blocks_answer=False) for _ in range(20))
    context.last_result = UnderstandingResult(result_id=uuid4(), snapshot_id=bundle.snapshot.snapshot_id, selected_documents=refs,
        operation="summarize", status="answered", message="仅供离线资源测试", plain_summary=text, answer=text,
        subjects=(Subject(subject_id="subject", label="模拟对象", document_refs=refs),), important_facts=facts,
        action_items=actions, issues=issues, evidence=evidence, sources=tuple(display(d) for d in docs),
        provenance=GenerationProvenance(llm_mode="mock", contains_mock_documents=True, is_mock=True), created_at=datetime.now(timezone.utc))
    context.history = tuple(DocumentTurn(role="user" if i % 2 == 0 else "assistant",
        content=(f"模拟历史{index}-{i}:" + "字" * 2000)[:2000], snapshot_id=bundle.snapshot.snapshot_id, selected_documents=refs) for i in range(20))
    context.turn = 10
    session.document_context = context


async def concurrent(store, ids, count):
    entered = 0
    release = asyncio.Event()
    samples, lag = [], []
    async def ticker():
        before = perf_counter(); await asyncio.sleep(.001)
        lag.append(max(0, (perf_counter() - before) * 1000 - 1))
    async def task(sid):
        nonlocal entered
        start = perf_counter()
        with store.transaction(sid):
            entered += 1
            await release.wait()
        samples.append((perf_counter() - start) * 1000)
    tick = asyncio.create_task(ticker())
    tasks = [asyncio.create_task(task(sid)) for sid in ids[:count]]
    while entered < count: await asyncio.sleep(0)
    held_memory = memory()
    release.set()
    await asyncio.gather(*tasks, tick)
    return {"active_transactions": count, "held_copies_memory": held_memory, "transaction_with_wait": stats(samples),
            "event_loop_delay_probe_ms": lag[0], "note": "含等待其他事务进入的时间；探针样本仅1个，不是生产延迟分位数"}


def run_case(kind, count, samples=10, warmup=2):
    gc.collect(); tracemalloc.start(); tracemalloc.reset_peak()
    baseline = memory(); start = perf_counter()
    store = SessionStore(Settings(session_max_count=500, session_max_messages=20, session_ttl_seconds=1800))
    for index in range(count):
        with store.transaction(None) as draft: fill_context(draft, index, kind)
    setup_seconds = perf_counter() - start
    ids = tuple(store.sessions)
    populated_memory = memory(); python_populated = tracemalloc.get_traced_memory()[0]
    def commit():
        with store.transaction(ids[0]) as draft: draft.last_query = "资源测试"
    def rollback():
        try:
            with store.transaction(ids[0]) as draft:
                draft.last_query = "不提交"
                raise RuntimeError("synthetic")
        except RuntimeError: pass
    for _ in range(warmup): commit(); rollback()
    result = {"workload": kind, "sessions": count, "setup_seconds": setup_seconds, "warmup": warmup,
        "baseline_memory": baseline, "populated_memory": populated_memory, "python_populated_bytes": python_populated,
        "deepcopy": timed(lambda: copy.deepcopy(store.sessions[ids[0]]), samples),
        "commit_transaction": timed(commit, samples), "rollback_transaction": timed(rollback, samples),
        "cleanup_scan_no_expiry": timed(store._expire, samples),
        "concurrency": [asyncio.run(concurrent(store, ids, n)) for n in sorted({1, min(8, count), min(32, count)})]}
    for session in store.sessions.values(): session.touched -= 1801
    start = perf_counter(); store._expire(); result["expired_cleanup_ms"] = (perf_counter() - start) * 1000
    assert not store.sessions
    del draft, session, store; gc.collect()
    current, peak = tracemalloc.get_traced_memory()
    result.update(python_after_cleanup_bytes=current, python_peak_bytes=peak, memory_after_cleanup=memory())
    tracemalloc.stop()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "evaluations/runs/information_api_v2/performance.json")
    parser.add_argument("--samples", type=int, default=10)
    args = parser.parse_args()
    if not 2 <= args.samples <= 100: parser.error("samples must be 2..100")
    rows = []
    for kind, count in [("empty", 1), ("short", 1), ("one_max", 1), ("max", 1), ("max", 50), ("max", 500)]:
        print(f"Benchmarking {kind}, {count} sessions", flush=True)
        row = run_case(kind, count, samples=args.samples)
        rows.append(row)
        print(json.dumps({"workload": kind, "sessions": count, "copy_p95_ms": row["deepcopy"]["p95_ms"],
                          "rss_bytes": row["populated_memory"]["rss_bytes"]}), flush=True)
    result = {"created_at": datetime.now(timezone.utc).isoformat(), "python": platform.python_version(),
        "platform": platform.platform(), "machine_architecture": platform.machine(), "logical_cpus": os.cpu_count(),
        "measurement": "offline_synthetic_with_tracemalloc", "real_api_calls": 0, "budget_approved": False,
        "limits": {"session_capacity": 500, "history_messages": 20, "documents_per_session": 3,
                   "codepoints_per_document": 12000, "snapshots_per_session": 2, "facts": 40, "evidence": 80, "issues": 20},
        "notes": ["峰值RSS是进程累计峰值，不是单个场景峰值", "tracemalloc启用会增加耗时和内存",
                  "复制只针对目标会话，内存含多个已填充会话及并发副本", "未确认生产性能预算，结果不构成SLA"], "cases": rows}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Saved {args.output}", flush=True)


if __name__ == "__main__": main()

import copy
import importlib.util
from pathlib import Path
import pytest
from app.config import Settings
from app.core.sessions import SessionStore
from app.core.errors import AppError

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("doc_bench", ROOT / "scripts/benchmark_document_sessions.py")
bench = importlib.util.module_from_spec(spec); spec.loader.exec_module(bench)


def test_maximum_document_state_can_copy_commit_and_roll_back_without_aliasing():
    store = SessionStore(Settings(session_max_count=2))
    with store.transaction(None) as draft:
        bench.fill_context(draft, 1, "max")
        sid = draft.id
    context = store.sessions[sid].document_context
    assert len(context.documents) == 3 and sum(len(d.raw_text) for d in context.documents.values()) == 36000
    assert len(context.snapshots) == 2 and len(context.history) == 20
    assert len(context.last_result.important_facts) == 40 and len(context.last_result.evidence) == 80
    cloned = copy.deepcopy(store.sessions[sid])
    cloned.document_context.history = ()
    assert len(context.history) == 20
    with pytest.raises(RuntimeError):
        with store.transaction(sid) as draft:
            draft.document_context.history = ()
            raise RuntimeError("simulate rollback")
    assert len(store.sessions[sid].document_context.history) == 20


def test_small_profile_records_actual_resource_measurements():
    row = bench.run_case("short", 1, samples=2, warmup=1)
    assert row["deepcopy"]["samples"] == 2 and row["deepcopy"]["p95_ms"] >= 0
    assert row["python_peak_bytes"] >= row["python_populated_bytes"] > 0
    assert row["populated_memory"]["rss_bytes"] > 0
    assert row["concurrency"][0]["active_transactions"] == 1

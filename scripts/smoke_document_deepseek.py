"""Two opt-in live calls through the real document API, only with server demo data.

No credentials, Authorization headers, upstream error bodies or user documents are logged.
Run from the project root: python scripts/smoke_document_deepseek.py --live
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Authorize up to two real DeepSeek calls with synthetic data")
    parser.add_argument("--output", type=Path, default=ROOT / "evaluations/runs/document_llm_wiring/live_result.json")
    args = parser.parse_args()
    if not args.live:
        parser.error("Explicit --live is required; no request has been sent")

    import httpx
    from fastapi.testclient import TestClient
    from app.config import Settings
    from app.main import create_app
    from app.core.llm.provider import OpenAICompatibleLLM

    try:
        configured = Settings.from_env()
        if (configured.llm_base_url.rstrip("/") != "https://api.deepseek.com"
                or configured.llm_model != "deepseek-flash"
                or not configured.llm_api_key.get_secret_value()):
            raise ValueError("Expected DeepSeek configuration")
        config = Settings.model_validate({**configured.model_dump(), "llm_mode": "mock",
            "document_llm_mode": "openai_compatible", "llm_json_mode": True, "llm_thinking": "disabled",
            "llm_max_tokens": 4096, "llm_timeout_seconds": 60})
    except Exception:
        print("Configuration unavailable: requires configured LLM_API_KEY, deepseek-flash and official DeepSeek base URL. No request sent.")
        return 2

    report = {"started_at": datetime.now(timezone.utc).isoformat(), "synthetic_data_only": True,
        "configuration": {"document_llm_mode": config.document_llm_mode, "legacy_llm_mode": config.llm_mode,
            "model": config.llm_model, "base_url": config.llm_base_url, "json_mode": True,
            "thinking": "disabled", "max_tokens": 4096, "timeout_seconds": 60,
            "note": "Explicit smoke-process overrides; no environment file changed"},
        "transport": "httpx.AsyncHTTPTransport (real network, no MockTransport)", "calls": [], "steps": []}

    class AuditedTransport(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request):
            payload = json.loads(request.content)
            data = json.loads(payload["messages"][1]["content"])
            entry = {"method": request.method, "endpoint": str(request.url), "model": payload["model"],
                "document_count": len(data["documents"]), "history_messages": len(data["history"])}
            report["calls"].append(entry)
            start = perf_counter()
            try:
                response = await super().handle_async_request(request)
                await response.aread()
                entry["http_status"] = response.status_code
                if response.status_code == 200:
                    try:
                        body = response.json()
                        entry["finish_reason"] = body["choices"][0].get("finish_reason")
                        entry["usage"] = {k: v for k, v in body.get("usage", {}).items()
                            if k in {"prompt_tokens", "completion_tokens", "total_tokens"} and type(v) is int}
                    except (ValueError, KeyError, IndexError, TypeError):
                        entry["response_structure"] = "invalid"
                return response
            except Exception as exc:
                entry["error_type"] = type(exc).__name__
                raise
            finally:
                entry["elapsed_ms"] = round((perf_counter() - start) * 1000, 2)

    exit_code = 1
    try:
        with TestClient(create_app(config)) as client:
            service = client.app.state.documents
            if type(service.llm) is not OpenAICompatibleLLM or service.understanding.llm is not service.llm:
                raise RuntimeError("Unexpected provider wiring")
            report["provider_class"] = type(service.llm).__name__
            original_understand = service.llm.understand_document
            async def observed_understand(request):
                candidate = await original_understand(request)
                # Dedicated synthetic run only: retain candidates to diagnose evidence
                # rejection without logging credentials or HTTP headers/error bodies.
                report.setdefault("synthetic_candidates", []).append(candidate.model_dump(mode="json"))
                return candidate
            service.llm.understand_document = observed_understand
            # Instrument the configured provider without replacing its implementation.
            service.llm.transport = AuditedTransport()
            loaded_response = client.post("/api/v1/documents", json={"mode": "search", "query": "模拟社区阅读会", "limit": 1})
            loaded = loaded_response.json()
            if loaded_response.status_code != 200 or not loaded.get("snapshot_id"):
                raise RuntimeError("Demo load failed")
            for question in ("几点开始？", "需要带什么？"):
                start = perf_counter()
                response = client.post("/api/v1/document-chat", json={"session_id": loaded["session_id"],
                    "snapshot_id": loaded["snapshot_id"], "selected_documents": [d["document_ref"] for d in loaded["documents"]],
                    "operation": "ask", "question": question})
                body = response.json()
                step = {"question": question, "http_status": response.status_code,
                    "elapsed_ms": round((perf_counter() - start) * 1000, 2)}
                report["steps"].append(step)
                if response.status_code != 200:
                    step["error_code"] = body.get("error", {}).get("code", "UNKNOWN")
                    break  # No retries and no Mock fallback.
                step["response"] = body  # Only server-owned synthetic data, after core validation.
                step["expected_provenance"] = body["result"]["provenance"] == {
                    "llm_mode": "openai_compatible", "contains_mock_documents": True, "is_mock": True}
                supported = "\n".join(f["value"] for f in body["result"]["important_facts"] if f["state"] == "supported")
                expected = ("09:00",) if question == "几点开始？" else ("居民服务卡", "报名回执")
                step["expected_facts_supported"] = all(value in supported for value in expected)
                print(json.dumps({k: v for k, v in step.items() if k != "response"}, ensure_ascii=False), flush=True)
            report["passed"] = (len(report["steps"]) == 2 and all(s.get("expected_provenance") for s in report["steps"])
                and len(report["calls"]) == 2 and all(c.get("http_status") == 200 and c.get("finish_reason") == "stop" for c in report["calls"]))
            report["pass_definition"] = "Provider/network/API/provenance smoke check; not answer-quality acceptance"
            report["answer_checks_passed"] = len(report["steps"]) == 2 and all(s.get("expected_facts_supported") for s in report["steps"])
            exit_code = 0 if report["passed"] else 1
    except Exception as exc:
        report["error_type"] = type(exc).__name__  # Never exception text or traceback.
        report["passed"] = False
    finally:
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"passed": report.get("passed", False), "network_calls": len(report["calls"]),
            "output": str(args.output)}, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

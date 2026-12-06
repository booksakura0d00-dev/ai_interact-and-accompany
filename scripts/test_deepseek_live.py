"""人工启动的真实验收，不被 pytest 自动运行；不重试、不回退、不保存密钥。"""
import argparse
import asyncio
import json
import logging
from pathlib import Path
import re
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.config import Settings
from app.core.dialogue import DialogueService
from app.core.errors import AppError
from app.core.llm.provider import OpenAICompatibleLLM
from app.integrations.knowledge.mock import MockKnowledgeService
from app.schemas.chat import ChatRequest, ConfirmRequest
from app.schemas.knowledge import KnowledgeResult, Source


class MeasuredProvider(OpenAICompatibleLLM):
    def __init__(self, settings):
        super().__init__(settings)
        self.metrics = []

    async def _complete(self, system, payload, structured=False):
        if len(self.metrics) >= 12:
            raise AppError("TEST_CALL_LIMIT", "测试已达到调用次数上限。", 400)
        metric = {"stage": "analyze" if structured else "answer"}
        self.metrics.append(metric)
        start = perf_counter()
        try:
            result = await super()._complete(system, payload, structured)
            metric["status"] = "ok"
            return result
        except AppError as exc:
            metric["status"] = exc.code
            raise
        finally:
            metric["seconds"] = round(perf_counter() - start, 3)


async def evaluate(settings):
    llm = MeasuredProvider(settings)
    dialogue = DialogueService(settings, llm, MockKnowledgeService())
    checks = []
    started = perf_counter()

    async def check(name, operation, predicate):
        start = perf_counter()
        result = await operation
        checks.append({"name": name, "passed": bool(predicate(result)), "seconds": round(perf_counter() - start, 3)})
        return result

    report = {"knowledge_mode": "mock", "live_api": True, "checks": checks}
    try:
        analysis = await check("connection_and_legal_intent_json", llm.analyze("手机字体怎么调大", [], None),
                               lambda result: bool(result.summary))
        report["analyze_result"] = analysis.model_dump(mode="json")
        evidence = KnowledgeResult(is_mock=True, results=[Source(title="人工模拟阅读活动",
            snippet="仅供测试的模拟资料：示例社区周日上午九点举办阅读活动。不是现实通知。",
            source_name="人工 Mock，非知乎检索", is_mock=True)])
        answer = await check("answer_chinese_from_mock_evidence", llm.answer("模拟阅读活动什么时候开始？", evidence),
                             lambda result: bool(re.search(r"[\u4e00-\u9fff]", result)) and "周日" in result and ("九" in result or "9" in result))
        report["answer_from_mock_evidence"] = answer
        await check("vague_input_clarifies", dialogue.chat(ChatRequest(text="帮我看看那个……昨天说的那个东西。")),
                    lambda result: result.status == "needs_clarification")
        first = await dialogue.chat(ChatRequest(text="请查询周六朝阳社区阅读活动的通知"))
        followup = await check("multi_turn_context", dialogue.chat(ChatRequest(text="就是刚才那个活动", session_id=first.session_id)),
            lambda result: "社区" in ((result.intent.query or "") + result.intent.summary + result.message))
        if followup.status == "needs_clarification":
            operation = dialogue.confirm(ConfirmRequest(session_id=first.session_id, confirmation_id=followup.confirmation_id,
                confirmed=False, corrected_text="不是周六，是周日"))
        else:
            operation = dialogue.chat(ChatRequest(session_id=first.session_id, text="不是周六，是周日"))
        corrected = await check("local_correction_preserves_task", operation,
            lambda result: "周日" in (result.intent.query or "") and "周六" not in (result.intent.query or "") and "社区" in (result.intent.query or ""))
        report["corrected_intent"] = corrected.intent.model_dump(mode="json")
        report["result"] = "PASS" if all(item["passed"] for item in checks) else "FAIL"
    except AppError as exc:
        report["result"] = "ERROR"
        report["error"] = {"code": exc.code, "http_status": exc.status_code, "retryable": exc.retryable}
        # 不输出上游正文、异常 traceback、请求头或配置值。
    except Exception:
        report["result"] = "ERROR"
        report["error"] = {"code": "UNEXPECTED_TEST_ERROR"}
    report["api_calls"] = llm.metrics
    report["total_seconds"] = round(perf_counter() - started, 3)
    return report


def main():
    parser = argparse.ArgumentParser(description="默认只检查配置；--run 才发起真实、可能计费的 DeepSeek 请求。")
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        settings = Settings.from_env()
    except Exception:
        print(json.dumps({"ready": False, "reason": "配置未完成或不合法；请在本地检查 backend/.env，不要发送密钥。"}, ensure_ascii=False))
        return 2
    ready = (settings.llm_mode == "openai_compatible" and settings.llm_model == "deepseek-flash"
             and settings.llm_base_url.rstrip("/") == "https://api.deepseek.com"
             and bool(settings.llm_api_key.get_secret_value()) and settings.llm_json_mode)
    if not args.run or not ready:
        print(json.dumps({"ready": ready, "network_calls": 0, "mode": "configuration_check_only"}, ensure_ascii=False))
        return 0 if ready else 2
    result = asyncio.run(evaluate(settings))
    output = json.dumps(result, ensure_ascii=False, indent=2)
    # 即便模型异常回显凭据，也在最终输出前脱敏。
    print(output.replace(settings.llm_api_key.get_secret_value(), "[REDACTED]"))
    return 0 if result["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())

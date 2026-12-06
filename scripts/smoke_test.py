"""启动真实 Uvicorn 子进程，经 TCP 完成闭环，结束后关闭自身启动的进程。"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import httpx

ROOT = Path(__file__).resolve().parents[1]


def main():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    environment = {
        **os.environ, "LLM_MODE": "mock", "DOCUMENT_LLM_MODE": "mock",
        "SPEECH_MODE": "mock", "KNOWLEDGE_MODE": "curated", "PYTHONUTF8": "1",
    }
    command = [sys.executable, "-m", "uvicorn", "app.main:app", "--app-dir", "backend", "--host", "127.0.0.1", "--port", str(port), "--no-access-log"]
    # Inherit stderr so structured stage logs cannot fill an unread pipe and block Uvicorn.
    process = subprocess.Popen(command, cwd=ROOT, env=environment, stdout=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError("Uvicorn failed to start")
                try:
                    if client.get("/health").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(.1)
            else:
                raise RuntimeError("Startup timed out")

            def post(path, body):
                result = client.post(path, json=body)
                result.raise_for_status()
                return result.json()

            first = post("/api/v1/chat", {"text": "养老金领取资格怎么认证"})
            pending = post("/api/v1/chat", {"text": "昨天说的那个", "session_id": first["session_id"]})
            assert pending["status"] == "needs_clarification" and pending["can_confirm"]
            answered = post("/api/v1/confirm", {"session_id": first["session_id"], "confirmation_id": pending["confirmation_id"], "confirmed": True})
            assert answered["status"] == "answered" and answered["is_mock"]
            assert answered["sources"][0]["url"] and "演示资料" in answered["sources"][0]["source_name"]
            pending = post("/api/v1/chat", {"text": "那个", "session_id": first["session_id"]})
            corrected = post("/api/v1/confirm", {"session_id": first["session_id"], "confirmation_id": pending["confirmation_id"], "confirmed": False, "corrected_text": "手机字体怎么调大"})
            assert corrected["status"] == "answered" and "手机" in corrected["intent"]["query"]
            risk = post("/api/v1/chat", {"text": "降压药可以多吃一片吗"})
            assert risk["intent"]["category"] == "high_risk" and not risk["sources"]
            assert client.post("/api/v1/chat", json={"text": " "}).status_code == 422
            print(json.dumps({"result": "PASS", "transport": "real TCP / Uvicorn", "checks": ["health", "chat", "clarification", "confirmation", "correction", "safety", "validation"], "mode": "mock"}, ensure_ascii=False))
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


if __name__ == "__main__":
    main()

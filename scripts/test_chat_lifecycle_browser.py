"""Run the Chromium chat tests against local FastAPI and a static frontend."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx


ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"


def serve_backend():
    import asyncio

    import uvicorn

    from app.config import Settings
    from app.core.llm.mock import MockLLM
    from app.integrations.knowledge.mock import MockKnowledgeService
    from app.main import create_app

    async def deny_upstream(*args, **kwargs):
        raise AssertionError("Browser fixture may not send upstream requests")

    httpx.AsyncHTTPTransport.handle_async_request = deny_upstream

    class BrowserLLM(MockLLM):
        def __init__(self):
            self.calls = {"timeout": 0, "held": 0, "click": 0}
            self.released = asyncio.Event()
            self.cancelled = 0

        async def analyze(self, text, history, last_query):
            if text in self.calls:
                return await super().analyze("手机字体怎么调大？" + text, [], None)
            return await super().analyze(text, history, last_query)

        async def answer(self, query, evidence):
            mode = next((key for key in self.calls if query.endswith(key)), None)
            if mode:
                self.calls[mode] += 1
            if mode == "timeout" and self.calls[mode] == 1:
                try:
                    await asyncio.Future()
                finally:
                    self.cancelled += 1
            if mode == "held":
                await self.released.wait()
            if mode == "click":
                await asyncio.sleep(.1)
            return await super().answer(query, evidence)

    llm = BrowserLLM()
    app = create_app(Settings(chat_answer_timeout_seconds=1.8, chat_turn_timeout_seconds=2.2,
                              chat_frontend_timeout_seconds=2.8),
                     llm=llm, knowledge=MockKnowledgeService())

    @app.get("/__browser_test/state")
    async def state():
        return {"calls": llm.calls, "cancelled": llm.cancelled,
                "sessions": len(app.state.dialogue.store.sessions),
                "busy": sum(entry.busy for entry in app.state.dialogue.store.sessions.values())}

    @app.post("/__browser_test/release")
    async def release():
        llm.released.set()
        return {"released": True}

    uvicorn.run(app, host=HOST, port=8000, access_log=False, log_level="warning")


@contextmanager
def server(args, url, env):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = subprocess.Popen([sys.executable, *args], cwd=ROOT, env=env, creationflags=flags)
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError("Local server exited on startup")
            try:
                if httpx.get(url, timeout=.6, trust_env=False).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            time.sleep(.08)
        else:
            raise RuntimeError("Local server did not become ready")
        yield
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=8)


def run():
    for port in (5173, 8000):
        with socket.socket() as probe:
            probe.bind((HOST, port))
    env = {**os.environ, "LLM_MODE": "mock", "DOCUMENT_LLM_MODE": "mock", "SPEECH_MODE": "mock",
           "KNOWLEDGE_MODE": "curated", "ZHIHU_ACCESS_SECRET": "", "PYTHONPATH": str(ROOT / "backend"),
           "CORS_ORIGINS": '["http://127.0.0.1:5173"]', "PYTHONUTF8": "1"}
    with server(["-m", "http.server", "5173", "--bind", HOST, "--directory", "frontend"],
                f"http://{HOST}:5173/", env):
        with server([str(__file__), "--fixture"], f"http://{HOST}:8000/health", env):
            subprocess.run(["node", str(ROOT / "scripts/chat_lifecycle_browser.cjs")], cwd=ROOT,
                           env=env, timeout=60, check=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--fixture"]:
        serve_backend()
    else:
        run()

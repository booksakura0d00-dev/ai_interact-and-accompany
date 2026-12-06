import asyncio
import json
import sys

import httpcore
import httpx
import pytest
from fastapi.testclient import TestClient
from httpcore._backends.auto import AutoBackend
from pydantic import ValidationError
from app.config import Settings
from app.core.errors import AppError
from app.core.llm.provider import OpenAICompatibleLLM
from app.main import create_app
from app.schemas.knowledge import KnowledgeQuery


def settings(**kwargs):
    return Settings(llm_mode="openai_compatible", llm_api_key="test-placeholder", llm_model="test-model", **kwargs)


def test_provider_request_and_schema():
    def handler(request):
        assert str(request.url) == "https://api.openai.com/v1/chat/completions"
        body = json.loads(request.content)
        assert body["model"] == "test-model" and "response_format" not in body
        data = {"category": "information", "summary": "社区活动", "confidence": .9, "query": "社区活动"}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data)}}]})
    provider = OpenAICompatibleLLM(settings(), httpx.MockTransport(handler))
    assert asyncio.run(provider.analyze("社区活动", [], None)).query == "社区活动"


@pytest.mark.parametrize("kind,code", [("timeout", "LLM_TIMEOUT"), ("auth", "LLM_UNAVAILABLE"), ("json", "LLM_INVALID_RESPONSE"), ("schema", "LLM_INVALID_RESPONSE"), ("empty", "LLM_INVALID_RESPONSE")])
def test_provider_failures_sanitized(kind, code):
    def handler(request):
        if kind == "timeout":
            raise httpx.ReadTimeout("sensitive-test-value", request=request)
        if kind == "auth":
            return httpx.Response(401, text="sensitive-test-value")
        if kind == "json":
            return httpx.Response(200, text="not json")
        content = "{}" if kind == "schema" else ""
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
    with pytest.raises(AppError) as error:
        asyncio.run(OpenAICompatibleLLM(settings(), httpx.MockTransport(handler)).analyze("文字", [], None))
    assert error.value.code == code and "sensitive-test-value" not in str(error.value)


def test_configuration_fail_fast_and_secret_repr():
    with pytest.raises(ValidationError):
        Settings(llm_mode="openai_compatible")
    with pytest.raises(ValidationError):
        settings(llm_base_url="http://remote.example/v1")
    assert "test-placeholder" not in repr(settings())


def test_environment_overrides_dotenv(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "mock")
    monkeypatch.setenv("SESSION_MAX_COUNT", "12")
    monkeypatch.setenv("CORS_ORIGINS", '["http://localhost:3000"]')
    config = Settings.from_env()
    assert config.session_max_count == 12 and config.cors_origins == ["http://localhost:3000"]



@pytest.fixture
def clean_proxy_env(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.delenv("REQUEST_METHOD", raising=False)
    # A nonempty env mapping also prevents urllib from consulting OS-wide proxy settings.
    monkeypatch.setenv("NO_PROXY", "unrelated.example.test")


@pytest.mark.parametrize(("variable", "base"), [
    ("HTTP_PROXY", "http://127.0.0.1:4567/v1"),
    ("HTTPS_PROXY", "https://model.example.test/v1"),
])
def test_provider_respects_http_and_https_proxy_env(clean_proxy_env, monkeypatch, variable, base):
    monkeypatch.setenv(variable, "http://127.0.0.1:8123")
    connections = []

    async def fail_at_proxy(self, host, port, *args, **kwargs):
        connections.append((host, port))
        raise httpcore.ConnectError("offline proxy stub")

    monkeypatch.setattr(AutoBackend, "connect_tcp", fail_at_proxy)
    with pytest.raises(AppError) as failure:
        asyncio.run(OpenAICompatibleLLM(settings(llm_base_url=base))._complete("test", {}))
    assert failure.value.code == "LLM_UNAVAILABLE"
    assert connections == [("127.0.0.1", 8123)]


def test_provider_honors_explicit_no_proxy(clean_proxy_env, monkeypatch):
    monkeypatch.setenv("ALL_PROXY", "invalid://127.0.0.1:1234")
    monkeypatch.setenv("NO_PROXY", "*")
    connections = []

    async def inspect_direct_route(self, host, port, *args, **kwargs):
        connections.append((host, port))
        raise httpcore.ConnectError("offline transport")

    monkeypatch.setattr(AutoBackend, "connect_tcp", inspect_direct_route)
    with pytest.raises(AppError) as failure:
        asyncio.run(OpenAICompatibleLLM(settings(llm_base_url="https://model.example.test/v1"))._complete("test", {}))
    assert failure.value.code == "LLM_UNAVAILABLE"
    assert connections == [("model.example.test", 443)]


@pytest.mark.parametrize(("scheme", "rejected"), [("socks5", False), ("socks5h", False), ("socks5", True)])
def test_socks_available_uses_local_proxy_without_direct_connection(clean_proxy_env, monkeypatch, scheme, rejected):
    async def verify():
        connected = []
        proxy_finished = asyncio.get_running_loop().create_future()

        async def simulated_proxy(reader, writer):
            try:
                greeting = await reader.readexactly(2)
                methods = await reader.readexactly(greeting[1])
                assert greeting[0] == 5 and 0 in methods
                if rejected:
                    writer.write(bytes((5, 255)))
                    await writer.drain()
                    proxy_finished.set_result(None)
                    return
                writer.write(b"\x05\x00")
                await writer.drain()

                command = await reader.readexactly(4)
                assert command[:3] == b"\x05\x01\x00"
                if command[3] == 1:
                    assert await reader.readexactly(4) == b"\x7f\x00\x00\x01"
                else:
                    assert command[3] == 3
                    length = (await reader.readexactly(1))[0]
                    assert await reader.readexactly(length) == b"127.0.0.1"
                assert int.from_bytes(await reader.readexactly(2), "big") == 4567
                writer.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
                await writer.drain()

                headers = await reader.readuntil(b"\r\n\r\n")
                assert headers.startswith(b"POST /v1/chat/completions HTTP/1.1")
                for header in headers.split(b"\r\n"):
                    if header.lower().startswith(b"content-length:"):
                        body = await reader.readexactly(int(header.split(b":", 1)[1]))
                        break
                assert json.loads(body)["model"] == "test-model"
                payload = json.dumps({"choices": [{"message": {"content": "loopback reply"}}]}).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                    + str(len(payload)).encode() + b"\r\nConnection: close\r\n\r\n" + payload
                )
                await writer.drain()
                proxy_finished.set_result(None)
            except Exception as exc:
                proxy_finished.set_exception(exc)
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(simulated_proxy, "127.0.0.1", 0) as server:
            proxy_port = server.sockets[0].getsockname()[1]
            monkeypatch.setenv("ALL_PROXY", f"{scheme}://127.0.0.1:{proxy_port}")
            connect_tcp = AutoBackend.connect_tcp

            async def only_the_proxy(self, host, port, *args, **kwargs):
                assert (host, port) == ("127.0.0.1", proxy_port)
                connected.append((host, port))
                return await connect_tcp(self, host, port, *args, **kwargs)

            monkeypatch.setattr(AutoBackend, "connect_tcp", only_the_proxy)
            provider = OpenAICompatibleLLM(settings(llm_base_url="http://127.0.0.1:4567/v1", llm_timeout_seconds=3))
            if rejected:
                with pytest.raises(AppError) as failure:
                    await provider._complete("test", {})
                assert failure.value.code == "LLM_PROXY_UNAVAILABLE" and failure.value.retryable
            else:
                assert await provider._complete("test", {}) == "loopback reply"
            await asyncio.wait_for(proxy_finished, 3)
            assert connected == [("127.0.0.1", proxy_port)]

    asyncio.run(verify())


@pytest.fixture
def no_proxy_connections(monkeypatch):
    async def block_connection(*args, **kwargs):
        pytest.fail("A broken proxy configuration attempted a network connection")

    monkeypatch.setattr(AutoBackend, "connect_tcp", block_connection)


@pytest.mark.parametrize(("proxy", "missing_support", "code"), [
    ("socks5://127.0.0.1:1234", True, "LLM_PROXY_DEPENDENCY_MISSING"),
    ("invalid://user:proxy-canary@127.0.0.1:1234", False, "LLM_PROXY_CONFIG_INVALID"),
    ("http://127.0.0.1:port-canary", False, "LLM_PROXY_CONFIG_INVALID"),
    ("socks5://", False, "LLM_PROXY_CONFIG_INVALID"),
    ("http://127.0.0.1:0", False, "LLM_PROXY_CONFIG_INVALID"),
])
def test_bad_proxy_fails_closed(clean_proxy_env, no_proxy_connections, monkeypatch, caplog, proxy, missing_support, code):
    monkeypatch.setenv("ALL_PROXY", proxy)
    if missing_support:
        monkeypatch.setitem(sys.modules, "socksio", None)
    with pytest.raises(AppError) as failure:
        asyncio.run(OpenAICompatibleLLM(settings(llm_base_url="https://model.example.test/v1"))._complete("test", {}))
    assert failure.value.code == code and failure.value.status_code == 503
    assert not failure.value.retryable and failure.value.__suppress_context__
    assert "canary" not in str(failure.value) + caplog.text


def test_llm_proxy_error_preserves_other_routes(clean_proxy_env, no_proxy_connections, monkeypatch, caplog):
    monkeypatch.setenv("HTTPS_PROXY", "invalid://user:proxy-canary@127.0.0.1:1234")
    monkeypatch.setenv("SPEECH_MODE", "mock")
    monkeypatch.setenv("KNOWLEDGE_MODE", "curated")
    with TestClient(create_app(settings(llm_base_url="https://model.example.test/v1"))) as client:
        failure = client.post("/api/v1/chat", json={"text": "查询手机字体"})
        assert failure.status_code == 503 and failure.json()["error"]["code"] == "LLM_PROXY_CONFIG_INVALID"
        assert "proxy-canary" not in failure.text + caplog.text
        assert client.get("/health").status_code == 200
        assert client.get("/api/v1/speech/capabilities").json()["mode"] == "mock"
        outcome = asyncio.run(client.app.state.dialogue.knowledge.search(
            KnowledgeQuery(query="手机字体怎么调大")
        ))
        assert outcome.results[0].source_name.startswith("演示资料")
        document = client.post("/api/v1/documents", json={
            "mode": "provided_text",
            "documents": [{"text": "【模拟资料】阅读活动定于2026年12月10日09:00在星灯社区二楼举行。"}],
        }).json()
        response = client.post("/api/v1/document-chat", json={
            "session_id": document["session_id"], "snapshot_id": document["snapshot_id"],
            "selected_documents": [document["documents"][0]["document_ref"]],
            "operation": "summarize", "question": None,
        })
        assert response.status_code == 200 and response.json()["result"]["provenance"]["is_mock"]

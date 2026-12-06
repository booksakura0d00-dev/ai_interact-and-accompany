import asyncio
from contextlib import asynccontextmanager
import json
import logging

import httpx
import pytest

from app.config import Settings
from app.core.llm.mock import MockLLM
from app.core.llm.provider import OpenAICompatibleLLM
from app.integrations.knowledge.mock import MockKnowledgeService
from app.main import create_app


PHONE = "手机字体怎么调大？"
INTENT = {"category": "knowledge", "summary": PHONE, "confidence": .95, "query": PHONE, "needs_confirmation": False}
LOG = "uvicorn.error.chat"


@asynccontextmanager
async def running(config=None, *, llm=None, knowledge=None):
    app = create_app(config or Settings(), llm=llm, knowledge=knowledge or MockKnowledgeService())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local.test") as client:
            yield app, client


async def chat(client, *, key=None, text=PHONE, session_id=None):
    headers = {"Idempotency-Key": key} if key is not None else {}
    return await client.post("/api/v1/chat", json={"text": text, "session_id": session_id}, headers=headers)


def error(response, status, code):
    assert response.status_code == status
    assert response.json()["status"] == "error"
    assert response.json()["error"]["code"] == code


def stage_logs(caplog):
    return [json.loads(record.getMessage()) for record in caplog.records if record.name == LOG]


class DelayedLLM(MockLLM):
    def __init__(self, stage):
        self.stage = stage
        self.cancelled = asyncio.Event()

    async def delay(self, stage):
        if self.stage == stage:
            try:
                await asyncio.Future()
            finally:
                self.cancelled.set()

    async def analyze(self, *args):
        await self.delay("intent")
        return await super().analyze(*args)

    async def answer(self, *args):
        await self.delay("answer")
        return await super().answer(*args)


class DelayedKnowledge(MockKnowledgeService):
    async def search(self, request):
        await asyncio.Future()


@pytest.mark.parametrize(("phase", "code", "where", "exception_type"), [
    ("intent", "CHAT_INTENT_TIMEOUT", "intent", "StageDeadlineExceeded"),
    ("knowledge", "KNOWLEDGE_TIMEOUT", "knowledge", "StageDeadlineExceeded"),
    ("answer", "CHAT_ANSWER_TIMEOUT", "answer", "StageDeadlineExceeded"),
    ("turn", "CHAT_TURN_TIMEOUT", "answer", "TurnDeadlineExceeded"),
])
def test_deadlines_use_smallest_budget_and_roll_back(phase, code, where, exception_type, caplog):
    caplog.set_level(logging.INFO, logger=LOG)

    async def scenario():
        llm = DelayedLLM("answer" if phase == "turn" else phase)
        config = Settings(**{f"chat_{phase}_timeout_seconds": .07})
        knowledge = DelayedKnowledge() if phase == "knowledge" else None
        async with running(config, llm=llm, knowledge=knowledge) as (app, client):
            result = await asyncio.wait_for(chat(client), 1)
            error(result, 504, code)
            assert app.state.dialogue.store.sessions == {}
            if phase != "knowledge":
                await asyncio.wait_for(llm.cancelled.wait(), 1)

    asyncio.run(scenario())
    rows = stage_logs(caplog)
    assert rows[-2]["stage"] == where and rows[-2]["exception_type"] == exception_type
    assert rows[-1]["stage"] == "turn" and rows[-1]["http_status"] == 504
    assert len({row["correlation_id"] for row in rows}) == 1


def test_late_answer_cannot_write_into_a_rolled_back_session():
    class CancellationSuppressingLLM(MockLLM):
        hold = False

        def __init__(self):
            self.release = asyncio.Event()
            self.caught_cancel = asyncio.Event()
            self.finished = asyncio.Event()

        async def answer(self, query, evidence):
            if not self.hold:
                return await super().answer(query, evidence)
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                self.caught_cancel.set()
                await self.release.wait()
                self.finished.set()
                return "STALE-LATE-ANSWER"

    async def scenario():
        provider = CancellationSuppressingLLM()
        async with running(Settings(chat_answer_timeout_seconds=.07), llm=provider) as (app, client):
            first = (await chat(client)).json()
            store = app.state.dialogue.store.sessions
            original = next(iter(store.values()))
            previous = list(original.history)
            provider.hold = True
            try:
                failure = await asyncio.wait_for(chat(client, session_id=first["session_id"]), 1)
                error(failure, 504, "CHAT_ANSWER_TIMEOUT")
                await asyncio.wait_for(provider.caught_cancel.wait(), 1)
                assert next(iter(store.values())) is original
                assert original.history == previous and original.turn == 1 and not original.busy
                provider.hold = False
                retry = await chat(client, session_id=first["session_id"])
                assert retry.json()["turn"] == 2
                successor = next(iter(store.values()))
            finally:
                provider.release.set()
            await asyncio.wait_for(provider.finished.wait(), 1)
            assert next(iter(store.values())) is successor
            assert successor.turn == 2 and "STALE-LATE-ANSWER" not in str(successor.history)

    asyncio.run(scenario())


def is_intent(request):
    return "history" in json.loads(json.loads(request.content)["messages"][-1]["content"])


def completion(text):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}


def external_settings(**kwargs):
    return Settings(llm_mode="openai_compatible", llm_api_key="sensitive-credential-canary",
                    llm_model="fixture-model", llm_json_mode=True, **kwargs)


@pytest.mark.parametrize("timeout", [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout])
def test_httpx_timeout_subtypes_remain_distinct_in_sanitized_logs(timeout, caplog):
    caplog.set_level(logging.INFO, logger=LOG)

    def stub(request):
        if is_intent(request):
            return httpx.Response(200, json=completion(json.dumps(INTENT)))
        raise timeout("sensitive-upstream-canary", request=request)

    async def scenario():
        config = external_settings()
        provider = OpenAICompatibleLLM(config, httpx.MockTransport(stub))
        async with running(config, llm=provider) as (_, client):
            error(await chat(client), 504, "LLM_TIMEOUT")

    asyncio.run(scenario())
    rows = stage_logs(caplog)
    assert [row["stage"] for row in rows] == ["intent", "knowledge", "answer", "turn"]
    intent, knowledge, answer, turn = rows
    assert knowledge['http_status'] is None and knowledge['response_received']
    assert knowledge['request_bytes'] > 0 and knowledge['response_bytes'] > 0
    assert intent["response_received"] and intent["http_status"] == 200 and intent["response_bytes"] > 0
    assert answer["exception_type"] == timeout.__name__ and not answer["response_received"]
    assert answer["http_status"] is None and answer["request_bytes"] > 0
    assert turn["request_bytes"] > 0 and turn["response_bytes"] > 0
    assert all(row["retry_count"] == 0 and row["model"] == "fixture-model" for row in rows)
    assert "sensitive-upstream-canary" not in caplog.text
    assert "sensitive-credential-canary" not in caplog.text and PHONE not in caplog.text


def test_stream_can_keep_arriving_but_turn_deadline_closes_transport_and_rolls_back(caplog):
    caplog.set_level(logging.INFO, logger=LOG)

    async def scenario():
        closed, transport_closed = asyncio.Event(), asyncio.Event()
        ticks = []

        class Trickle(httpx.AsyncByteStream):
            async def __aiter__(self):
                while True:
                    ticks.append(1)
                    yield b" "
                    await asyncio.sleep(.012)

            async def aclose(self):
                closed.set()

        class Transport(httpx.MockTransport):
            async def aclose(self):
                if ticks:
                    transport_closed.set()

        def stub(request):
            if is_intent(request):
                return httpx.Response(200, json=completion(json.dumps(INTENT)))
            return httpx.Response(200, stream=Trickle())

        config = external_settings(chat_turn_timeout_seconds=.16, llm_read_timeout_seconds=.06)
        provider = OpenAICompatibleLLM(config, Transport(stub))
        async with running(config, llm=provider) as (app, client):
            error(await asyncio.wait_for(chat(client), 1), 504, "CHAT_TURN_TIMEOUT")
            await asyncio.wait_for(closed.wait(), 1)
            await asyncio.wait_for(transport_closed.wait(), 1)
            assert len(ticks) > 1 and not app.state.dialogue.store.sessions

    asyncio.run(scenario())
    answer = next(row for row in stage_logs(caplog) if row["stage"] == "answer")
    assert answer["response_received"] and answer["http_status"] == 200
    assert answer["exception_type"] == "TurnDeadlineExceeded" and answer["response_bytes"] > 0


def test_legacy_read_timeout_and_explicit_network_phase_configuration():
    async def scenario():
        legacy = OpenAICompatibleLLM(external_settings(llm_timeout_seconds=60))
        async with legacy._client() as client:
            assert client.timeout.as_dict() == {"connect": 4, "read": 60, "write": 5, "pool": 2}
        explicit = OpenAICompatibleLLM(external_settings(llm_timeout_seconds=60,
            llm_connect_timeout_seconds=3, llm_read_timeout_seconds=12,
            llm_write_timeout_seconds=6, llm_pool_timeout_seconds=1))
        async with explicit._client() as client:
            assert client.timeout.as_dict() == {"connect": 3, "read": 12, "write": 6, "pool": 1}

    asyncio.run(scenario())
    with pytest.raises(ValueError, match="CHAT_FRONTEND_TIMEOUT_SECONDS"):
        Settings(chat_turn_timeout_seconds=45)


class CountingLLM(MockLLM):
    def __init__(self, *, hold=False):
        self.calls = 0
        self.hold = hold
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def answer(self, *args):
        self.calls += 1
        self.entered.set()
        if self.hold:
            await self.release.wait()
        return await super().answer(*args)


def test_first_turn_replay_returns_original_entire_response_and_no_key_remains_optional():
    async def scenario():
        provider = CountingLLM()
        async with running(llm=provider) as (app, client):
            first = await chat(client, key="first")
            assert first.status_code == 200 and first.json()["turn"] == 1
            replay = await chat(client, key="first")
            assert replay.json() == first.json() and provider.calls == 1
            assert len(app.state.dialogue.store.sessions) == 1
            conflict = await chat(client, key="first", session_id=first.json()["session_id"])
            error(conflict, 409, "IDEMPOTENCY_CONFLICT")
            assert (await chat(client)).json()["session_id"] != first.json()["session_id"]
            assert provider.calls == 2

    asyncio.run(scenario())


def test_parallel_requests_do_not_start_second_generation_or_evict_running_key():
    async def scenario():
        provider = CountingLLM(hold=True)
        now = [0.]
        config = Settings(chat_idempotency_max_entries=1, chat_idempotency_ttl_seconds=1)
        async with running(config, llm=provider) as (app, client):
            app.state.chat_idempotency.clock = lambda: now[0]
            owner = asyncio.create_task(chat(client, key="first"))
            try:
                await asyncio.wait_for(provider.entered.wait(), 1)
                now[0] = 2
                duplicate, mismatch, new = await asyncio.gather(
                    chat(client, key="first"), chat(client, key="first", text="养老金"), chat(client, key="second"),
                )
                error(duplicate, 409, "IDEMPOTENCY_IN_PROGRESS")
                error(mismatch, 409, "IDEMPOTENCY_CONFLICT")
                error(new, 503, "IDEMPOTENCY_CAPACITY")
                assert provider.calls == 1
            finally:
                provider.release.set()
            first = await owner
            assert first.status_code == 200
            now[0] = 2.5
            assert (await chat(client, key="first")).json() == first.json()
            error(await chat(client, key="second"), 503, "IDEMPOTENCY_CAPACITY")
            now[0] = 3.1
            assert (await chat(client, key="second")).status_code == 200
            assert provider.calls == 2

    asyncio.run(scenario())


def test_timeout_marks_key_uncertain_and_different_explicit_key_can_start_a_new_turn():
    async def scenario():
        provider = CountingLLM(hold=True)
        async with running(Settings(chat_answer_timeout_seconds=.07), llm=provider) as (app, client):
            failure = await chat(client, key="slow")
            error(failure, 504, "CHAT_ANSWER_TIMEOUT")
            assert not app.state.dialogue.store.sessions
            provider.hold = False
            error(await chat(client, key="slow"), 409, "IDEMPOTENCY_UNCERTAIN")
            error(await chat(client, key="slow", text="养老金"), 409, "IDEMPOTENCY_CONFLICT")
            assert provider.calls == 1
            assert (await chat(client, key="explicit-new")).status_code == 200
            assert provider.calls == 2
            entries = app.state.chat_idempotency._entries
            assert len(entries["slow"].fingerprint) == 64 and entries["slow"].response is None

    asyncio.run(scenario())


def test_header_contract_preflight_and_frontend_budget_discovery():
    async def scenario():
        async with running(Settings(chat_frontend_timeout_seconds=46)) as (_, client):
            info = await client.get("/health")
            assert info.json()["chat_frontend_timeout_ms"] == 46000
            schema = (await client.get("/openapi.json")).json()
            operation = schema["paths"]["/api/v1/chat"]["post"]
            assert any(p["name"] == "Idempotency-Key" and not p["required"] for p in operation["parameters"])
            assert set(schema["components"]["schemas"]["ChatRequest"]["properties"]) == {"text", "session_id"}
            preflight = await client.options("/api/v1/chat", headers={
                "Origin": "http://127.0.0.1:5173", "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type, Idempotency-Key",
            })
            assert preflight.status_code == 200 and "Idempotency-Key" in preflight.headers["Access-Control-Allow-Headers"]
            error(await chat(client, key="invalid key"), 422, "VALIDATION_ERROR")

    asyncio.run(scenario())

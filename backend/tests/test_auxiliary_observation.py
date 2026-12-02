"""Auxiliary request evidence from HTTP sent to an isolated loopback provider."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest
import redis

from agent.llm_system import auxiliary_observation as observer, request_capture, request_capture_api
from agent.llm_system import request_capture_store as storage


OWNER = "auxiliary_test_owner"
CONVERSATION = "auxiliary-test-conversation"


@pytest.fixture
def archive(tmp_path, monkeypatch):
    path = tmp_path / "private" / "archive.sqlite3"
    monkeypatch.setattr(storage, "archive_path", lambda: path)
    monkeypatch.setattr(storage, "PLAINTEXT_CAPTURE_OWNERS", {OWNER})
    observer.install_httpx_observer()
    yield storage.CaptureStore(path)
    request_capture._writer.jobs.join()


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    bodies = []
    replies = []

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            bodies.append(body)
            status, kind, result = replies.pop(0)
            if status is None:
                return
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", bodies, replies
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def usage_json(prompt, output, cached=None):
    usage = {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output}
    if cached is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    return usage


def chat_reply(content, usage, *, streaming=False, tool=None):
    message = {"content": content, "role": "assistant"}
    if tool:
        message["tool_calls"] = [{
            "id": "call_1", "type": "function", "index": 0,
            "function": {"name": tool, "arguments": "{}"},
        }]
    chunk = {
        "id": "completion-local", "model": "local", "created": 1,
        "object": "chat.completion.chunk" if streaming else "chat.completion",
        "choices": [{"index": 0, "finish_reason": "tool_calls" if tool else "stop",
                     ("delta" if streaming else "message"): message}],
        "usage": usage,
    }
    data = json.dumps(chunk).encode()
    if streaming:
        return (200, "text/event-stream", b"data: " + data + b"\n\ndata: [DONE]\n\n")
    return (200, "application/json", data)


def test_title_litellm_attempts_off_on_and_owner(archive, provider, monkeypatch):
    from agent.conversation_system import title_agent

    base, bodies, replies = provider
    bundle = SimpleNamespace(litellm_model="openai/local", logical_model_id="local",
                             api_key="synthetic-header-credential", api_base=base)
    monkeypatch.setattr(title_agent, "_auxiliary_task_litellm_bundle", lambda *_: bundle)
    monkeypatch.setattr(title_agent, "get_time_offset", lambda _: "")
    messages = [{"role": "user", "content": "api_key=synthetic-body-token"}]
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-title-1", "rq1")
    replies.extend([
        chat_reply("no decision", usage_json(15, 2)),
        chat_reply('{"need_update":false}', usage_json(20, 3, 0)),
    ])
    result = title_agent._suggest_conversation_title_sync("current", messages, "rq1", 0, "model", origin)
    assert result[:2] == (False, None)
    assert archive.rows(OWNER, CONVERSATION, after=0, limit=5) == []
    rows = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert [(r["attempt"], r["outcome"], r["input_tokens"], r["cached_tokens"]) for r in rows] == [
        (1, "missing_decision", 15, None), (2, "completed", 20, 0),
    ]
    assert len({r["batch_id"] for r in rows}) == 1
    archive.enable(OWNER, CONVERSATION)
    replies.extend([(400, "application/json", b'{"error":{"message":"synthetic failure"}}')])
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-title-2", "rq2")
    assert title_agent._suggest_conversation_title_sync("current", messages, "rq2", 0, "model", origin) == (False, None, None)
    request_capture._writer.jobs.join()
    rows = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert rows[-1]["run_id"] == "main-title-2"
    assert rows[-1]["http_status"] == 400
    assert rows[-1]["operation_outcome"] == "failed"
    assert rows[-1]["input_tokens"] is None
    raw, = archive.rows(OWNER, CONVERSATION, after=0, limit=5)
    assert raw["payload_plaintext"] == bodies[-1]
    assert b"synthetic-body-token" in bodies[-1]
    assert b"synthetic-header-credential" not in bodies[-1]
    assert rows[-1]["archived_attempt_id"] == raw["attempt_id"]
    monkeypatch.setattr(request_capture_api, "get_conversation", lambda _: {"user_id": OWNER})
    assert len(request_capture_api.auxiliary_requests(CONVERSATION, 0, 20, OWNER)["records"]) == 3
    from fastapi import FastAPI

    async def query():
        api = FastAPI()
        api.include_router(request_capture_api.router)
        path = f"/api/conversations/{CONVERSATION}/request-capture/auxiliary-requests"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
            api.dependency_overrides[request_capture_api.get_current_user_id] = lambda: "auxiliary_test_intruder"
            assert (await client.get(path)).status_code == 404
            api.dependency_overrides[request_capture_api.get_current_user_id] = lambda: OWNER
            response = await client.get(path)
            assert response.status_code == 200
            assert len(response.json()["records"]) == 3

    asyncio.run(query())


def test_parallel_runs_and_unobserved_failure(archive, provider):
    base, _, replies = provider
    replies.extend([chat_reply("", usage_json(1, 0)), chat_reply("", usage_json(2, 0, 0))])
    archive.enable(OWNER, CONVERSATION)

    def complete(run):
        origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, run, run)
        with observer.observe(origin, stage="title", model="local", step=1):
            with httpx.Client(trust_env=False) as client:
                client.post(base + "/chat/completions", content=json.dumps({"run": run}))

    with ThreadPoolExecutor(2) as executor:
        list(executor.map(complete, ["main-a", "main-b"]))
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-missing", "rq")
    with pytest.raises(RuntimeError, match="before send"):
        with observer.observe(origin, stage="title", model="local", step=1):
            raise RuntimeError("before send")
    request_capture._writer.jobs.join()
    raw = archive.rows(OWNER, CONVERSATION, after=0, limit=5)
    assert {row["run_id"]: json.loads(row["payload_plaintext"])["run"] for row in raw} == {
        "main-a": "main-a", "main-b": "main-b",
    }
    rows = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert rows[-1]["outcome"] == "unobserved"
    assert rows[-1]["operation_outcome"] == "failed"
    assert rows[-1]["archived_attempt_id"] is None


def test_steward_bridge_and_usage_attribution(archive, provider, request, monkeypatch):
    import server
    from agent.memory_system import steward, steward_tasks

    isolated_redis = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket)
    base, bodies, replies = provider
    archive.enable(OWNER, CONVERSATION)
    replies.extend([
        chat_reply('{"deepest":"conversation"}', usage_json(31, 4), streaming=True),
        chat_reply("no tool", usage_json(41, 5, 0), streaming=True),
        chat_reply(None, usage_json(42, 6, 16), streaming=True, tool="memory_steward_done"),
    ])
    monkeypatch.setattr(steward, "get_litellm_model_and_kwargs",
                        lambda _: ("openai/local", {"api_base": base, "api_key": "synthetic"}))
    monkeypatch.setattr(steward, "ensure_agent_soul_file_exists", lambda *args: None)
    monkeypatch.setattr(steward, "get_agentf_text", lambda *args: "")
    monkeypatch.setattr(steward_tasks, "accumulate_user_usage_for_request", lambda *args: None)
    result = {}
    monkeypatch.setattr(steward_tasks, "patch_conversation_root_meta", lambda _, __, patch: result.update(patch))
    key = f"conversation:{OWNER}:{CONVERSATION}"
    isolated_redis.set(key, json.dumps({"usage_runs": [{"run_id": "main-memory", "usage": {}}]}))
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-memory", "memory-rq")
    asyncio.run(steward_tasks._run_memory_steward_background_serialized(
        isolated_redis, OWNER, key, "main-memory", "default",
        [{"role": "user", "content": "synthetic conversation"}],
        "openai/local", "memory-rq", 0, "2026-12-01", lambda _: "", CONVERSATION,
        llm=server._FlopsLLMStreamClient(), origin=origin,
    ))
    request_capture._writer.jobs.join()
    samples = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert [(s["stage"], s["step"], s["cached_tokens"]) for s in samples] == [
        ("memory_router", 1, None), ("memory_conversation", 1, 0), ("memory_conversation", 2, 16),
    ]
    assert {s["run_id"] for s in samples} == {"main-memory"}
    assert len({s["batch_id"] for s in samples}) == 1
    assert [row["payload_plaintext"] for row in archive.rows(OWNER, CONVERSATION, after=0, limit=5)] == bodies
    assert result["usage_runs"][0]["usage"]["prompt_tokens"] == 114


def test_agent_scope_archive_and_revocation(archive, provider, request, monkeypatch):
    from agent.conversation_system import agent_run_crypto, protected_reply
    from infra import redis_clients

    isolated_redis = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket)
    monkeypatch.setattr(redis_clients, "redis_client_user", isolated_redis)
    key = f"conversation:{OWNER}:{CONVERSATION}"
    meta = {"bound_agent_id": "default", "agent_binding_revision": "binding1", "encrypted": False}
    isolated_redis.set(key, json.dumps(meta))
    isolated_redis.set(f"agent:{OWNER}:default", json.dumps({
        "encrypted": True, "k_agent_blob": "synthetic-wrapped-agent-key",
    }))
    base, bodies, replies = provider
    archive.enable(OWNER, CONVERSATION)
    auth = protected_reply.RunAuthorization.admit(isolated_redis, OWNER, CONVERSATION, "default")
    assert auth is not None
    crypto = agent_run_crypto.AgentRunCrypto(auth, "main-protected", b"k" * 32)
    monkeypatch.setattr(request_capture_api, "get_conversation", lambda _: {"user_id": OWNER})
    replies.extend([chat_reply("", usage_json(1, 1)), chat_reply("", usage_json(2, 1, 0))])
    assert archive.status(OWNER, CONVERSATION)["enabled"] is True
    token = agent_run_crypto.active_agent_run_crypto.set(crypto)
    auth_token = protected_reply.active_run_authorization.set(auth)
    try:
        origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-protected", "rq")

        def send():
            with observer.observe(origin, stage="memory_day", model="local", step=1):
                with httpx.Client(trust_env=False) as client:
                    client.post(base + "/chat/completions", content=b'{"token":"synthetic"}')

        send()
        request_capture._writer.jobs.join()
        raw, = archive.rows(OWNER, CONVERSATION, after=0, limit=5)
        assert raw["encoding"] == storage.AGENT_ENCODING
        assert raw["payload_plaintext"] is None
        assert request_capture.read_record(raw, crypto.derive_key("request-capture"))[0] == bodies[0]
        assert len(request_capture_api.auxiliary_requests(CONVERSATION, 0, 20, OWNER)["records"]) == 1
        isolated_redis.set(key, json.dumps({**meta, "agent_binding_revision": "revoked"}))
        send()
        request_capture._writer.jobs.join()
        assert len(archive.rows(OWNER, CONVERSATION, after=0, limit=5)) == 1
        assert request_capture_api.auxiliary_requests(CONVERSATION, 0, 20, OWNER)["records"] == []
        assert request_capture_api.records(CONVERSATION, 0, 5, OWNER)["records"] == []
    finally:
        protected_reply.active_run_authorization.reset(auth_token)
        agent_run_crypto.active_agent_run_crypto.reset(token)


def test_native_responses_and_transport_failure(archive, provider):
    from agent.llm_system.responses_backend import ResponsesBackendConfig, iter_responses_events

    base, bodies, replies = provider
    archive.enable(OWNER, CONVERSATION)
    native_usage = {"input_tokens": 100, "output_tokens": 12,
                    "input_tokens_details": {"cached_tokens": 0}}
    event = {"type": "response.completed", "response": {"usage": native_usage}}
    replies.extend([
        (200, "text/event-stream", b"data: " + json.dumps(event).encode() + b"\n\n"),
        (None, "", b""),
    ])
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-native", "req")
    config = ResponsesBackendConfig(name="test_local", base_url=base, use_proxy=False)

    async def run():
        with observer.observe(origin, stage="memory_recent", model="native/model", step=1):
            assert [item async for item in iter_responses_events({"input": "native exact"}, "secret-header", config)] == [event]
        with pytest.raises(httpx.RemoteProtocolError):
            with observer.observe(origin, stage="memory_recent", model="native/model", step=2):
                async with httpx.AsyncClient(trust_env=False) as client:
                    await client.post(base + "/responses", content=b'{"input":"sent before disconnect"}')

    asyncio.run(run())
    request_capture._writer.jobs.join()
    rows = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert [(r["input_tokens"], r["output_tokens"], r["cached_tokens"], r["outcome"]) for r in rows] == [
        (100, 12, 0, "completed"), (None, None, None, "transport_error"),
    ]
    assert [row["payload_plaintext"] for row in archive.rows(OWNER, CONVERSATION, after=0, limit=5)] == bodies
    assert all(b"secret-header" not in body for body in bodies)

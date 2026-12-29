"""Auxiliary request evidence from HTTP sent to an isolated loopback provider."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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
    request_capture._metadata_writer.jobs.join()


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with loopback_provider() as result:
        yield result


@contextmanager
def loopback_provider(tls=None):
    class Received(list):
        def __init__(self):
            super().__init__()
            self.targets = []

    bodies = Received()
    replies = []

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            bodies.append(body)
            bodies.targets.append(self.path)
            status, kind, result = replies.pop(0)
            if callable(result):
                result = result()
            if status is None:
                return
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        def do_CONNECT(self):
            self.send_error(403, "Local proxy refuses CONNECT")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    scheme = "http"
    if tls is not None:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"{scheme}://127.0.0.1:{server.server_port}/v1", bodies, replies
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
    request_capture._writer.jobs.join()
    assert archive.rows(OWNER, CONVERSATION, after=0, limit=5) == []
    rows = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert [(r["attempt"], r["operation_outcome"], r["input_tokens"], r["cached_tokens"]) for r in rows] == [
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
        with observer.observe(origin, stage="title", model="local", step=1), observer.endpoint(base + "/chat/completions", "chat_completions"):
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
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "1")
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
    replies.extend([chat_reply("", usage_json(i, 1)) for i in (1, 2, 3, 4)])
    assert archive.status(OWNER, CONVERSATION)["enabled"] is True
    token = agent_run_crypto.active_agent_run_crypto.set(crypto)
    auth_token = protected_reply.active_run_authorization.set(auth)
    try:
        origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-protected", "rq")

        def revoke():
            isolated_redis.set(key, json.dumps({**meta, "agent_binding_revision": "revoked"}))

        def send(*, revoke_after=False, revoke_before_copy=False):
            def trace(name, _):
                if revoke_before_copy and name == "http11.send_request_body.complete":
                    revoke()

            with observer.observe(origin, stage="memory_day", model="local", step=1) as operation, observer.endpoint(base + "/chat/completions", "chat_completions"):
                with httpx.Client(trust_env=False) as client:
                    client.post(base + "/chat/completions", content=b'{"token":"synthetic"}', extensions={"trace": trace})
                if revoke_after:
                    assert operation.exchanges[0].request is not None
                    revoke()
                elif not auth.authorized(isolated_redis):
                    assert operation.exchanges[0].request is None

        send()
        request_capture._writer.jobs.join()
        raw, = archive.rows(OWNER, CONVERSATION, after=0, limit=5)
        assert raw["encoding"] == storage.AGENT_ENCODING
        assert raw["payload_plaintext"] is None
        assert request_capture.read_record(raw, crypto.derive_key("request-capture"))[0] == bodies[0]
        assert len(request_capture_api.auxiliary_requests(CONVERSATION, 0, 20, OWNER)["records"]) == 1
        send(revoke_before_copy=True)
        request_capture._writer.jobs.join()
        isolated_redis.set(key, json.dumps(meta))
        send(revoke_after=True)
        send()
        request_capture._writer.jobs.join()
        observed = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=10)
        assert [r["capture_requested"] for r in observed] == [1, 1, 1, 0]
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
            with observer.observe(origin, stage="memory_recent", model="native/model", step=2), observer.endpoint(base + "/responses", "responses"):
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


def test_target_scope_mock_evidence_and_redirect(archive, provider):
    base, bodies, replies = provider
    archive.enable(OWNER, CONVERSATION)
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-evidence", "req")
    target = base + "/chat/completions"
    replies.append((302, "application/json", b"{}"))

    def mocked(request):
        request.extensions.get("trace", lambda *a: None)("http11.send_request_body.complete", {})
        return httpx.Response(200, json={"usage": usage_json(11, 2)})

    with observer.observe(origin, stage="title", model="local", step=1), observer.endpoint(target, "chat_completions"):
        with httpx.Client(transport=httpx.MockTransport(mocked)) as client:
            client.post("https://external.invalid/v1/chat/completions", json={"external": True})
            client.post(base + "/not-the-model/chat/completions", json={"wrong_path": True})
            client.post(target, json={"mocked": True})
        with httpx.Client(trust_env=False) as client:
            client.post(target, json={"redirect": True})
    request_capture._writer.jobs.join()
    rows = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert [(r["outcome"], r["send_evidence"], r["http_status"]) for r in rows] == [
        ("completed", "unconfirmed", 200), ("http_redirect", "httpcore_body_sent", 302),
    ]
    raw, = archive.rows(OWNER, CONVERSATION)
    assert raw["payload_plaintext"] == bodies[0]


def test_interrupted_stream_retry_large_event_and_sync_in_loop(archive, provider):
    base, bodies, replies = provider
    archive.enable(OWNER, CONVERSATION)
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-interrupted", "req")
    target = base + "/chat/completions"
    replies.extend([
        (200, "text/event-stream", b'data: {"choices":[]}\n\n'),
        (200, "text/event-stream", b"data: " + b"x" * (2 * 1024 * 1024 + 8) + b"\n\n"
         b'data: {"usage":\r\ndata: {"input_tokens":29,"output_tokens":4,"cached_tokens":0}}\r\n\r\ndata: [DONE]\n\n'),
    ])

    async def run():
        # This deliberately exercises the sync send path on a thread with an
        # existing event loop. Only the local test server is contacted.
        with observer.observe(origin, stage="title", model="local", step=1), observer.endpoint(target, "chat_completions"):
            with httpx.Client(trust_env=False) as client:
                with client.stream("POST", target, content=b'{"attempt":1}') as res:
                    list(res.iter_bytes())
                with client.stream("POST", target, content=b'{"attempt":2}') as res:
                    list(res.iter_bytes())

    asyncio.run(run())
    request_capture._writer.jobs.join()
    rows = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert [(r["http_attempt"], r["outcome"], r["cached_tokens"]) for r in rows] == [
        (1, "stream_interrupted", None), (2, "completed", 0),
    ]
    captured = archive.rows(OWNER, CONVERSATION)
    assert [r["payload_plaintext"] for r in captured] == bodies
    assert captured[1]["cached_tokens"] == rows[1]["cached_tokens"] == 0


def test_native_error_does_not_escape_into_framework_log(archive, provider, monkeypatch, caplog):
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "1")
    import logging
    import server
    from agent.memory_system import steward, steward_tasks
    from agent.llm_system.responses_backend import ResponsesBackendConfig

    base, _, replies = provider
    config = ResponsesBackendConfig(name="local_native", base_url=base, use_proxy=False, log_diagnostics=True)
    monkeypatch.setattr(server, "_responses_backend_for_kwargs", lambda _: config)
    monkeypatch.setattr(steward, "get_litellm_model_and_kwargs", lambda _: ("openai/local", {"api_key": "synthetic"}))
    monkeypatch.setattr(steward, "get_agentf_text", lambda *args: "")
    monkeypatch.setattr(steward, "ensure_agent_soul_file_exists", lambda *args: None)
    secret = "synthetic-provider-echo"
    replies.append((400, "application/json", json.dumps({"error":{"message":secret}}).encode()))
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-error", "req")

    def completion(**kwargs):
        return asyncio.run(steward_tasks._collect_steward_completion(server._FlopsLLMStreamClient(), **kwargs))

    with caplog.at_level(logging.DEBUG, logger="flops_agent.engine.runner"):
        steward.run_memory_steward_after_turn_sync(
            object(), OWNER, "default", [{"role": "user", "content": secret}],
            "openai/local", "req", 0, lambda _: "", "2026-12-02", CONVERSATION,
            requested_phases=["conversation"], completion=completion, origin=origin,
        )
    request_capture._writer.jobs.join()
    assert secret not in caplog.text
    failure, = [row for row in caplog.records if "runner failed" in row.getMessage()]
    error = failure.exc_info[1]
    assert str(error) == "Memory steward model request failed"
    assert error.__cause__ is None and error.__context__ is None
    row, = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert row["http_status"] == 400 and row["operation_outcome"] == "failed"
    assert archive.rows(OWNER, CONVERSATION) == []


def test_auxiliary_finish_after_stop_updates_only_existing_body(archive, provider):
    base, bodies, replies = provider
    archive.enable(OWNER, CONVERSATION)
    target = base + "/chat/completions"
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-stop", "req")
    replies.extend([chat_reply("", usage_json(1, 1)), chat_reply("", usage_json(2, 1))])
    with observer.observe(origin, stage="title", model="local", step=1), observer.endpoint(target, "chat_completions"):
        httpx.post(target, json={"first": True})
    request_capture._writer.jobs.join()
    row, = archive.rows(OWNER, CONVERSATION)
    # Simulate a pending row from the pre-fix writer, followed by /stop.
    with archive.connect(write=True) as conn:
        conn.execute("UPDATE attempts SET outcome='pending' WHERE attempt_id=?", (row["attempt_id"],))
    archive.disable(OWNER, CONVERSATION)
    request_capture._writer.submit("finish", row["attempt_id"], ({"outcome": "completed"}, origin.__class__(
        OWNER, CONVERSATION, "local", purpose="title",
    )), row["capture_id"])
    with observer.observe(origin, stage="title", model="local", step=2), observer.endpoint(target, "chat_completions"):
        httpx.post(target, json={"second": True})
    request_capture._writer.jobs.join()
    finished, = archive.rows(OWNER, CONVERSATION)
    assert finished["outcome"] == "completed" and finished["payload_plaintext"] == bodies[0]
    assert len(archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)) == 2


def test_first_archive_initialization_across_processes(tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys

    path = tmp_path / "private" / "archive.sqlite3"
    # Recreate the published-but-uninitialized file at the race boundary.
    storage.CaptureStore(path)._private(create=True)
    root = Path(__file__).resolve().parents[2]
    code = """
from pathlib import Path
import sys
from agent.llm_system.request_capture_store import CaptureStore
store = CaptureStore(Path(sys.argv[1]))
store.add_auxiliary([('owner', 'conv', sys.argv[2], None, 'batch', 'title', 1, 1,
    None, sys.argv[2], None, 0, 'local', None, 0, 1, None, 'unobserved', 'failed',
    None, None, None, None, 'unconfirmed', None)])
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (root / "backend", root / "backend/flops_agent/src")))}
    processes = [subprocess.Popen([sys.executable, "-c", code, str(path), str(i)], env=env) for i in range(8)]
    assert [proc.wait(timeout=30) for proc in processes] == [0] * 8
    rows = storage.CaptureStore(path).auxiliary_rows("owner", "conv", after=0, limit=20)
    assert {row["run_id"] for row in rows} == set(map(str, range(8)))


def test_native_retry_after_first_200_without_terminal(archive, provider, monkeypatch):
    import server
    from agent.llm_system.responses_backend import ResponsesBackendConfig
    from agent.memory_system.steward_tasks import _collect_steward_completion

    base, bodies, replies = provider
    config = ResponsesBackendConfig(name="test_native_retry", base_url=base, use_proxy=False)
    monkeypatch.setattr(server, "_responses_backend_for_kwargs", lambda _: config)
    monkeypatch.setattr(server._FlopsLLMStreamClient, "_BACKOFFS", (0.0, 0.0))
    terminal = {"type": "response.completed", "response": {"usage": {"input_tokens": 8, "output_tokens": 1}}}
    replies.extend([
        (200, "text/event-stream", b'data: {"type":"response.created"}\n\n'),
        (200, "text/event-stream", b"data: " + json.dumps(terminal).encode() + b"\n\n"),
    ])
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-native-retry", "rq")

    async def run():
        with observer.observe(origin, stage="memory_router", model="local", step=1):
            await _collect_steward_completion(
                server._FlopsLLMStreamClient(), model="openai/local", api_key="synthetic",
                messages=[{"role": "user", "content": "test retry"}],
            )
            # A new opt-in generation cannot retroactively authorize either send.
            archive.enable(OWNER, CONVERSATION)

    asyncio.run(run())
    request_capture._writer.jobs.join()
    assert len(bodies) == 2
    rows = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert [(r["http_attempt"], r["outcome"], r["http_status"], r["operation_outcome"]) for r in rows] == [
        (1, "stream_interrupted", 200, None), (2, "completed", 200, "completed"),
    ]
    assert rows[1]["input_tokens"] == 8
    assert archive.rows(OWNER, CONVERSATION) == []



def test_proxy_connect_is_not_evidence_of_model_post(archive, provider):
    base, bodies, _ = provider
    archive.enable(OWNER, CONVERSATION)
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-proxy", "req")
    target = "https://upstream.invalid/v1/chat/completions"
    with pytest.raises(httpx.ProxyError):
        with observer.observe(origin, stage="title", model="local", step=1), observer.endpoint(target, "chat_completions"):
            with httpx.Client(proxy=base.removesuffix("/v1"), trust_env=False) as client:
                client.post(target, json={"not_sent": True})
    request_capture._writer.jobs.join()
    row, = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert row["outcome"] == "transport_error" and row["send_evidence"] == "unconfirmed"
    assert bodies == [] and archive.rows(OWNER, CONVERSATION) == []


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("setting", ["OPENAI_BASE_URL", "OPENAI_API_BASE", "sdk_base", "explicit"])
def test_litellm_uses_configured_openai_endpoint(archive, provider, monkeypatch, setting, asynchronous):
    import litellm

    base, bodies, replies = provider
    archive.enable(OWNER, CONVERSATION)
    replies.append(chat_reply('{"need_update":false}', usage_json(9, 2, 0)))
    monkeypatch.setattr(litellm, "api_base", base if setting == "sdk_base" else None)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    if setting.startswith("OPENAI_"):
        monkeypatch.setenv(setting, base)
    # Prove precedence without allowing the negative endpoint to be contacted.
    if setting != "OPENAI_API_BASE":
        monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:1")
    if setting in {"sdk_base", "explicit"}:
        monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1")
    route = {"api_base": base} if setting == "explicit" else {}
    request = dict(model="openai/local", api_key="synthetic", num_retries=0,
                   messages=[{"role": "user", "content": "configured endpoint"}], **route)
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-openai-base", "rq")

    async def run():
        await litellm.acompletion(**request)

    with observer.observe(origin, stage="title", model="openai/local", step=1), observer.endpoint(
        observer.chat_endpoint("openai/local", route.get("api_base")), "chat_completions",
    ):
        if asynchronous:
            asyncio.run(run())
        else:
            litellm.completion(**request)

    request_capture._writer.jobs.join()
    meta, = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    raw, = archive.rows(OWNER, CONVERSATION)
    assert meta["capture_requested"] and meta["capture_checked_at"] >= meta["observed_at"]
    assert raw["payload_plaintext"] == bodies[0]
    assert meta["http_status"] == 200 and meta["cached_tokens"] == 0


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("explicitly_disabled", [False, True])
def test_disabled_body_never_retained_and_send_snapshot_survives_generation_change(archive, provider, asynchronous, explicitly_disabled):
    base, bodies, replies = provider
    target = base + "/chat/completions"
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-consent", "rq")
    if explicitly_disabled:
        archive.enable(OWNER, CONVERSATION)
        archive.disable(OWNER, CONVERSATION)
    replies.extend([chat_reply("", usage_json(1, 1)) for _ in range(2)])

    async def send(stream):
        with observer.observe(origin, stage="title", model="local", step=1) as operation, observer.endpoint(target, "chat_completions"):
            if stream:
                async with httpx.AsyncClient(trust_env=False) as client:
                    response = await client.post(target, json={"capture": False})
            else:
                response = httpx.post(target, json={"capture": False})
            assert response.status_code == 200
            assert operation.exchanges[0].request is None
            assert operation.exchanges[0].capture_generation is None
            archive.enable(OWNER, CONVERSATION)
        with observer.observe(origin, stage="title", model="local", step=2) as operation, observer.endpoint(target, "chat_completions"):
            if stream:
                async with httpx.AsyncClient(trust_env=False) as client:
                    await client.post(target, json={"capture": True})
            else:
                httpx.post(target, json={"capture": True})
            assert operation.exchanges[0].request.content == bodies[1]
            archive.disable(OWNER, CONVERSATION)
            archive.enable(OWNER, CONVERSATION)

    asyncio.run(send(asynchronous))
    request_capture._writer.jobs.join()
    rows = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert [r["capture_requested"] for r in rows] == [0, 1]
    assert all(row["capture_checked_at"] is not None for row in rows)
    assert archive.rows(OWNER, CONVERSATION) == []
    assert observer._retained_body_bytes == 0


@pytest.mark.parametrize("metadata_full", [False, True])
def test_live_body_budget_and_metadata_lane_under_saturation(archive, provider, monkeypatch, metadata_full):
    from threading import Event

    base, _, replies = provider
    target = base + "/chat/completions"
    archive.enable(OWNER, CONVERSATION)
    replies.extend([chat_reply("", usage_json(1, 1)) for _ in range(2)])
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-budget", "rq")
    monkeypatch.setattr(observer, "_BODY_BUDGET", 20)
    monkeypatch.setattr(request_capture, "defer_auxiliary", lambda *_: False)
    run_on_metadata_lane = Event()

    def wrap_metadata_lane(job):
        def run():
            run_on_metadata_lane.set()
            job()
        return False if metadata_full else request_capture._metadata_writer.submit("auxiliary", run, None, "test")

    monkeypatch.setattr(request_capture, "defer_auxiliary_metadata", wrap_metadata_lane)
    with observer.observe(origin, stage="title", model="local", step=1) as operation, observer.endpoint(target, "chat_completions"):
        for _ in range(2):
            httpx.post(target, content=b'{"body":"0123456"}')
        assert [exchange.request is not None for exchange in operation.exchanges] == [True, False]
        assert 0 < observer._retained_body_bytes <= 20
    request_capture._metadata_writer.jobs.join()
    assert run_on_metadata_lane.is_set() is not metadata_full
    assert len(archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)) == 2
    assert archive.rows(OWNER, CONVERSATION) == []
    assert observer._retained_body_bytes == 0


@pytest.fixture
def https_proxy(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from ipaddress import ip_address
    import select
    import socket
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(hours=1))
                   .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
                   .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                   .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "tls.pem", tmp_path / "tls-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert_path, key_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")

    with loopback_provider(tls) as (base, bodies, replies):
        target = httpx.URL(base)
        tunnels = []

        class Proxy(BaseHTTPRequestHandler):
            def do_CONNECT(self):
                # A wrong SDK endpoint gets a local rejection. Never dial it.
                if self.path != f"127.0.0.1:{target.port}":
                    self.send_error(403)
                    return
                tunnels.append(self.path)
                with socket.create_connection(("127.0.0.1", target.port), timeout=5) as upstream:
                    self.send_response(200)
                    self.end_headers()
                    while True:
                        ready, _, _ = select.select([self.connection, upstream], [], [], 5)
                        if not ready:
                            return
                        for source in ready:
                            data = source.recv(65536)
                            if not data:
                                return
                            destination = upstream if source is self.connection else self.connection
                            destination.sendall(data)

            def log_message(self, *args):
                pass

        proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        thread = Thread(target=proxy.serve_forever)
        thread.start()
        try:
            for variable in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
                monkeypatch.setenv(variable, f"http://127.0.0.1:{proxy.server_port}")
            yield base, bodies, replies, tunnels
        finally:
            proxy.shutdown()
            thread.join()
            proxy.server_close()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(("model", "variable"), [
    ("openai/local", "OPENAI_BASE_URL"),
    ("openrouter/openai/gpt-4o-mini", "OPENROUTER_API_BASE"),
    ("minimax/MiniMax-M2.1", "MINIMAX_API_BASE"),
    ("minimax/MiniMax-M2.1", "sdk_base"),
    ("minimax/MiniMax-M2.1", "minimax_root"),
    ("dashscope/qwen-turbo", "DASHSCOPE_API_BASE"),
])
def test_litellm_provider_https_connect(archive, https_proxy, monkeypatch, model, variable, asynchronous):
    import litellm

    from litellm.caching.llm_caching_handler import LLMClientCache

    base, bodies, replies, tunnels = https_proxy
    cache = LLMClientCache()
    monkeypatch.setattr(litellm, "in_memory_llm_clients_cache", cache)
    monkeypatch.setattr(litellm, "api_base", base if variable == "sdk_base" else None)
    if variable == "sdk_base":
        monkeypatch.setenv("MINIMAX_API_BASE", "https://127.0.0.1:1/v1")
    elif variable == "minimax_root":
        monkeypatch.setenv("MINIMAX_API_BASE", base.removesuffix("/v1"))
    else:
        monkeypatch.setenv(variable, base)
    archive.enable(OWNER, CONVERSATION)
    replies.append(chat_reply("local reply", usage_json(15, 3, 0)))
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-proxy-sdk", "rq")
    request = dict(model=model, api_key="synthetic", num_retries=0, timeout=5,
                   messages=[{"role": "user", "content": "local proxy regression"}])

    async def run():
        try:
            await litellm.acompletion(**request)
        finally:
            for client in list(cache.cache_dict.values()):
                close = getattr(client, "aclose", None) or getattr(client, "close", None)
                if close is not None:
                    result = close()
                    if asyncio.iscoroutine(result):
                        await result

    with observer.observe(origin, stage="title", model=model, step=1), observer.endpoint(
        observer.chat_endpoint(model, None), "chat_completions",
    ):
        if asynchronous:
            asyncio.run(run())
        else:
            try:
                litellm.completion(**request)
            finally:
                cache.flush_cache()
    request_capture._writer.jobs.join()
    assert len(bodies) == len(tunnels) == 1
    meta, = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    raw, = archive.rows(OWNER, CONVERSATION)
    assert meta["send_evidence"] == ("aiohttp_body_sent" if asynchronous else "httpcore_body_sent")
    assert raw["payload_plaintext"] == bodies[0]


@pytest.mark.parametrize("asynchronous", [False, True])
def test_openai_base_query_uses_real_sdk_request_target(archive, provider, monkeypatch, asynchronous):
    import litellm

    base, received, replies = provider
    sentinel = "synthetic-routing-query"
    monkeypatch.setattr(litellm, "api_base", None)
    monkeypatch.setenv("OPENAI_BASE_URL", base + "?tenant=" + sentinel)
    archive.enable(OWNER, CONVERSATION)
    replies.append(chat_reply("local reply", usage_json(13, 2)))
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-query", "rq")
    call = dict(model="openai/local", api_key="synthetic", num_retries=0,
                messages=[{"role": "user", "content": "local request"}])

    async def run():
        await litellm.acompletion(**call)

    with observer.observe(origin, stage="title", model=call["model"], step=1), observer.endpoint(
        observer.chat_endpoint(call["model"], None), "chat_completions",
    ):
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as unrelated:
            unrelated.post("https://unrelated.invalid/v1/?tenant=" + sentinel + "chat/completions")
        if asynchronous:
            asyncio.run(run())
        else:
            litellm.completion(**call)

    request_capture._writer.jobs.join()
    meta, = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    raw, = archive.rows(OWNER, CONVERSATION)
    from importlib.metadata import version

    # Validate independently of the observer. These SDK releases normalize
    # the trailing slash differently when the base contains a query.
    expected = {
        "2.37.0": f"/v1?tenant={sentinel}/chat/completions",
        "3.57.0": f"/v1/?tenant={sentinel}chat/completions",
    }
    if version("openai") in expected:
        assert received.targets == [expected[version("openai")]]
    else:
        assert len(received.targets) == 1 and sentinel in received.targets[0]
    assert meta["http_status"] == 200 and meta["input_tokens"] == 13
    assert raw["payload_plaintext"] == received[0]
    assert sentinel not in repr(meta) and sentinel not in repr(raw)


@pytest.mark.parametrize("transport", ["sync", "async", "aiohttp"])
@pytest.mark.parametrize("rotate", [False, True])
def test_stop_before_send_completion_keeps_no_body_snapshot(archive, provider, monkeypatch, transport, rotate):
    import litellm
    from aiohttp.http_writer import StreamWriter

    base, received, replies = provider
    target = base + "/chat/completions"
    archive.enable(OWNER, CONVERSATION)
    replies.append(chat_reply("local reply", usage_json(11, 2)))
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-stop-before-copy", "rq")

    def stop():
        archive.disable(OWNER, CONVERSATION)
        if rotate:
            archive.enable(OWNER, CONVERSATION)

    if transport == "aiohttp":
        write = StreamWriter.write

        async def write_then_stop(writer, chunk, *args, **kwargs):
            await write(writer, chunk, *args, **kwargs)
            stop()

        monkeypatch.setattr(StreamWriter, "write", write_then_stop)

    def trace(name, _):
        if name == "http11.send_request_body.complete":
            stop()

    async def async_trace(name, info):
        await asyncio.to_thread(trace, name, info)

    async def send():
        if transport == "aiohttp":
            await litellm.acompletion(model="openai/local", api_base=base, api_key="synthetic",
                                     messages=[{"role": "user", "content": "local"}])
        else:
            async with httpx.AsyncClient(trust_env=False) as client:
                await client.post(target, json={"body": "local"}, extensions={"trace": async_trace})

    with observer.observe(origin, stage="title", model="local", step=1) as operation, observer.endpoint(target, "chat_completions"):
        if transport == "sync":
            with httpx.Client(trust_env=False) as client:
                client.post(target, json={"body": "local"}, extensions={"trace": trace})
        else:
            asyncio.run(send())
        exchange, = operation.exchanges
        assert exchange.capture_generation is not None  # opt-in at body start
        assert archive.status(OWNER, CONVERSATION)["enabled"] is rotate
        assert exchange.request is None  # inspect memory before writer runs

    request_capture._writer.jobs.join()
    row, = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert len(received) == 1 and row["capture_requested"] == 1
    assert row["send_evidence"].endswith("_body_sent")
    assert archive.rows(OWNER, CONVERSATION) == []


def test_active_lookup_observes_other_connection_stop_and_enable(archive):
    other = storage.CaptureStore(archive.path)
    assert archive.active_control(OWNER, CONVERSATION) is None
    other.enable(OWNER, CONVERSATION)
    before = archive.active_control(OWNER, CONVERSATION)
    other.disable(OWNER, CONVERSATION)
    assert archive.active_control(OWNER, CONVERSATION) is None
    other.enable(OWNER, CONVERSATION)
    assert archive.active_control(OWNER, CONVERSATION)["capture_id"] != before["capture_id"]


def test_missing_archive_skips_executor_without_creating_control(archive, monkeypatch):
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-no-archive", "rq")
    exchange = observer.Exchange("chat_completions")

    async def unexpected_worker(*args, **kwargs):
        pytest.fail("no committed capture control can exist without the archive")

    monkeypatch.setattr(asyncio, "to_thread", unexpected_worker)
    asyncio.run(observer._check_capture_async(exchange, origin))
    assert exchange.capture_checked_at is not None
    assert exchange.capture_generation is None and not archive.path.exists()



def test_aiohttp_stop_after_second_grant_before_response_headers(archive, provider, monkeypatch):
    from threading import Event
    import litellm

    base, received, replies = provider
    archive.enable(OWNER, CONVERSATION)
    granted = Event()
    real_check = observer._may_retain

    def observe_grant(exchange, context):
        allowed = real_check(exchange, context)
        if allowed and exchange.send_evidence == "aiohttp_body_sent":
            granted.set()
        return allowed

    def respond():
        assert granted.wait(5), "the real aiohttp body-send check never returned a grant"
        archive.disable(OWNER, CONVERSATION)
        return chat_reply("local reply", usage_json(19, 3))[2]

    monkeypatch.setattr(observer, "_may_retain", observe_grant)
    replies.append((200, "application/json", respond))
    origin = request_capture.auxiliary_origin(OWNER, CONVERSATION, "main-stop-after-grant", "rq")

    async def send():
        await litellm.acompletion(
            model="openai/local", api_base=base, api_key="synthetic", num_retries=0, timeout=8,
            messages=[{"role": "user", "content": "local request"}],
        )

    with observer.observe(origin, stage="title", model="openai/local", step=1) as operation, observer.endpoint(
        base + "/chat/completions", "chat_completions",
    ):
        asyncio.run(send())
        assert granted.is_set() and not archive.status(OWNER, CONVERSATION)["enabled"]
        exchange, = operation.exchanges
        assert exchange.request is None  # verify before the archive writer can intervene

    request_capture._writer.jobs.join()
    meta, = archive.auxiliary_rows(OWNER, CONVERSATION, after=0, limit=20)
    assert len(received) == 1 and meta["send_evidence"] == "aiohttp_body_sent"
    assert meta["capture_requested"] == 1 and meta["input_tokens"] == 19
    assert archive.rows(OWNER, CONVERSATION) == []

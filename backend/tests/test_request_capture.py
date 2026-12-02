"""Synthetic transport/storage checks; root conftest provides DB isolation.

No live model, real user, credential, production DB or production payload is used.
"""
import asyncio
import base64
import copy
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv
from agent.llm_system import request_capture as capture
from agent.llm_system import request_capture_store as storage
from agent.llm_system import request_capture_api as api
from agent.llm_system import responses_backend as core
from agent.llm_system.siwc_stream import SIWC_BACKEND_CONFIG
from agent.llm_system.deepseek_responses import DEEPSEEK_BACKEND_CONFIG

# Optional adapters may be developed independently in a shared checkout. The
# archive's core tests must not require committing another writer's new files.
try:
    from agent.llm_system.codex_stream import CODEX_BACKEND_CONFIG, session_cache_key
    HAS_CODEX = True
except ModuleNotFoundError as exc:
    if exc.name != "agent.llm_system.codex_stream":
        raise
    CODEX_BACKEND_CONFIG = SIWC_BACKEND_CONFIG
    HAS_CODEX = False
    def session_cache_key(user, conversation):
        import uuid
        return str(uuid.uuid5(uuid.NAMESPACE_URL, user + ":" + conversation))

try:
    from agent.llm_system.responses_metadata import NativeHistory, fingerprint
except ModuleNotFoundError as exc:
    if exc.name != "agent.llm_system.responses_metadata":
        raise
    NativeHistory = None

USER = "test-capture-owner"
CONV = "test-capture-conversation"
KEY = bytes(range(32))
PRIVATE = "synthetic-private-prefix-should-never-appear-on-disk"
SECRET = "synthetic-transport-credential-never-persist"
REAL_ASYNC_CLIENT = httpx.AsyncClient


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(capture, "_writer", capture._Writer())
    capture.build_identity.cache_clear()
    yield storage.CaptureStore()
    capture._writer.jobs.join()


def context(**overrides):
    return capture.CaptureContext(**{"user_id": USER, "conversation_id": CONV, "model": "test-capture-owner:codex/synthetic",
                                     "run_id": "test-run", "request_id": "test-request", "step": 3,
                                     "runner_attempt": 2, "retry": 1, **overrides})


def terminal(usage=None, kind="response.completed"):
    return [{"type": "response.output_text.delta", "delta": "synthetic answer"},
            {"type": kind, "response": {"usage": usage or {"input_tokens": 4096, "input_tokens_details": {"cached_tokens": 2048}, "output_tokens": 3}, "output": []}}]


def transport(monkeypatch, events=None, status=200):
    seen = []
    client = REAL_ASYNC_CLIENT

    def handle(request):
        seen.append((request.content, dict(request.headers)))
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "synthetic failure"}})
        payload = "".join("data: " + json.dumps(e) + "\n\n" for e in (events if events is not None else terminal()))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=payload)

    def factory(*args, **kwargs):
        kwargs.pop("proxy", None)
        return client(*args, transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(core.httpx, "AsyncClient", factory)
    return seen


def run(body, config=CODEX_BACKEND_CONFIG, ctx=None, key=KEY):
    async def execute():
        token = set_active_kconv(key) if key is not None else None
        try:
            with capture.scope(ctx or context()):
                return [item async for item in core.iter_chat_chunks(copy.deepcopy(body), SECRET, config)]
        finally:
            clear_active_kconv(token)
    return asyncio.run(execute())


def body():
    return {"model": "openai/synthetic", "messages": [{"role": "system", "content": PRIVATE}, {"role": "user", "content": "synthetic input"}],
            "prompt_cache_key": session_cache_key(USER, CONV)}


def rows(archive):
    capture._writer.jobs.join()
    return archive.rows(USER, CONV)


def test_plain_conversation_capture_requires_compatible_run_encryption(archive):
    from agent.conversation_system.protected_reply import RunAuthorization, active_run_authorization

    archive.enable(USER, CONV)
    assert capture.owner_control(context()) is not None
    token = active_run_authorization.set(RunAuthorization(USER, CONV, ("agent", "binding", "key")))
    try:
        assert capture.owner_control(context()) is None
    finally:
        active_run_authorization.reset(token)


def test_revoked_recommendation_capture_is_dropped_before_disk_write(archive):
    control = archive.enable(USER, CONV)
    revoked = context(purpose="reply_recommendation", authorized=lambda: False)
    assert capture._writer.submit("start", {}, ({}, revoked), control["capture_id"])
    assert rows(archive) == []


def test_stop_during_recommendation_does_not_archive_late_response_summary(archive, monkeypatch):
    archive.enable(USER, CONV)
    transport(monkeypatch)
    event = capture.Attempt.event

    def stop_on_response(attempt, item):
        if item["type"] == "response.completed":
            capture._writer.jobs.join()
            archive.disable(USER, CONV)
        event(attempt, item)

    monkeypatch.setattr(capture.Attempt, "event", stop_on_response)
    run(body(), ctx=context(purpose="reply_recommendation"))
    [record] = rows(archive)
    assert record["outcome"] == "pending" and record["usage_json"] is None


def test_default_off_creates_no_file_or_writer(archive, monkeypatch):
    transport(monkeypatch)
    assert run(body())
    assert not archive.path.exists()
    assert capture._writer.thread is None


@pytest.mark.parametrize("config", [CODEX_BACKEND_CONFIG, SIWC_BACKEND_CONFIG, DEEPSEEK_BACKEND_CONFIG])
def test_exact_serializer_encryption_usage_and_unchanged_wire(archive, monkeypatch, config):
    seen = transport(monkeypatch)
    original = body()
    run(original, config)
    archive.enable(USER, CONV)
    run(original, config)
    assert original == body()
    assert seen[0] == seen[1]  # Actual bytes AND headers/cache identity.
    record, = rows(archive)
    raw, private = capture.decrypt_record(record, KEY)
    assert raw == seen[1][0]
    assert record["input_tokens"] == 4096 and record["cached_tokens"] == 2048
    assert record["runner_attempt"] == 2 and record["retry"] == 1 and record["http_attempt"] == 1
    assert record["outcome"] == "completed" and record["http_status"] == 200
    assert record["duration_ms"] >= record["first_event_ms"] >= 0
    assert record["build_id"] and private["wire_encoding"] == "httpx-request-content"
    assert archive.path.stat().st_mode & 0o777 == 0o600
    assert archive.path.parent.stat().st_mode & 0o777 == 0o700
    for file in archive.path.parent.iterdir():
        data = file.read_bytes()
        assert PRIVATE.encode() not in data and SECRET.encode() not in data and KEY not in data
        assert file.stat().st_mode & 0o077 == 0
    with archive.connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM attempts")


@pytest.mark.skipif(not HAS_CODEX or NativeHistory is None, reason="native Codex adapter is not installed")
@pytest.mark.parametrize("plaintext", [False, True])
def test_native_history_is_captured_after_adapter(archive, monkeypatch, plaintext):
    if plaintext:
        monkeypatch.setattr(storage, "PLAINTEXT_CAPTURE_OWNERS", frozenset({USER}))
    seen = transport(monkeypatch)
    archive.enable(USER, CONV)
    request = body()
    message = {"role": "assistant", "content": "visible synthetic answer"}
    message["_responses_history"] = NativeHistory([
        {"type": "reasoning", "id": "rs_synthetic", "encrypted_content": "synthetic-provider-native-state", "summary": []},
        {"type": "message", "id": "msg_synthetic", "role": "assistant", "content": [{"type": "output_text", "text": message["content"]}]}], fingerprint(message))
    request["messages"].extend([message, {"role": "user", "content": "next synthetic turn"}])
    run(request)
    record, = rows(archive)
    raw, _ = capture.read_record(record, None if plaintext else KEY)
    assert raw == seen[0][0]
    assert b"synthetic-provider-native-state" in raw
    assert b"_responses_history" not in raw


@pytest.mark.parametrize("change", ["other_user", "other_conversation", "missing_key", "expired", "stopped"])
def test_scope_fences_and_missing_key_never_fall_back(archive, monkeypatch, change):
    seen = transport(monkeypatch)
    control = archive.enable(USER, CONV)
    ctx, key = context(), KEY
    if change == "other_user": ctx = context(user_id="test-unrelated-owner")
    if change == "other_conversation": ctx = context(conversation_id="test-unrelated-conversation")
    if change == "missing_key": key = None
    if change == "expired":
        with archive.connect(write=True) as conn: conn.execute("UPDATE controls SET expires_at=0")
    if change == "stopped": archive.disable(USER, CONV)
    run(body(), ctx=ctx, key=key)
    assert len(seen) == 1 and rows(archive) == []
    if change == "missing_key":
        assert capture.counters(control["capture_id"])["missing_conversation_key"] == 1


@pytest.mark.parametrize("content", [SECRET, '{"access_token":"synthetic-value"}', "https://example.invalid/image?access_token=synthetic-value"])
def test_credential_payload_redacted_without_mutating_request(archive, monkeypatch, content):
    seen = transport(monkeypatch)
    control = archive.enable(USER, CONV)
    request = body();request["messages"][1]["content"] = content
    run(request)
    assert content in json.loads(seen[0][0])["input"][0]["content"][0]["text"]
    [record] = rows(archive)
    raw, private = capture.read_record(record, KEY)
    assert json.loads(raw)["input"][0]["content"][0]["text"] != content
    assert content.encode() not in raw
    assert private["wire_encoding"] == "credential-redacted-json"
    assert archive.status(USER, CONV)["persistent_skip_counts"] == {}
    assert record["capture_id"] == control["capture_id"]


def test_caps_do_not_block_provider_and_disable_rechecks_queue(archive, monkeypatch):
    seen = transport(monkeypatch)
    archive.enable(USER, CONV, max_requests=1)
    run(body());rows(archive);run(body())
    assert len(seen) == 2 and len(rows(archive)) == 1
    assert archive.status(USER, CONV)["enabled"] is False
    archive.enable(USER, CONV, max_bytes=1024)
    request = body();request["messages"][0]["content"] = "synthetic-long" * 300
    run(request);rows(archive)
    assert archive.status(USER, CONV)["last_reason"] == "capacity"


def test_storage_failure_preserves_network_success(archive, monkeypatch):
    seen = transport(monkeypatch)
    control = archive.enable(USER, CONV)
    def fail(*args): raise sqlite3.OperationalError("synthetic disk failure")
    monkeypatch.setattr(storage.CaptureStore, "start", fail)
    assert run(body())
    assert len(seen) == 1 and rows(archive) == []
    assert capture.counters(control["capture_id"])["storage_error"] == 1


def test_unknown_cache_is_null_and_failed_attempt_keeps_body(archive, monkeypatch):
    archive.enable(USER, CONV)
    transport(monkeypatch, events=terminal({"input_tokens": 10, "output_tokens": 1}))
    run(body())
    record, = rows(archive)
    assert record["cached_tokens"] is None
    with monkeypatch.context() as patch:
        transport(patch, status=429)
        with pytest.raises(core.ResponsesUpstreamError): run(body())
    records = rows(archive)
    assert len(records) == 2 and records[-1]["outcome"] == "error" and records[-1]["http_status"] == 429
    assert capture.decrypt_record(records[-1], KEY)[0]


def test_aad_rejects_wrong_owner_and_wrong_key(archive, monkeypatch):
    transport(monkeypatch);archive.enable(USER, CONV);run(body())
    record, = rows(archive)
    with pytest.raises(Exception):capture.decrypt_record(record, b"z" * 32)
    with pytest.raises(Exception):capture.decrypt_record({**record, "conversation_id": "test-other"}, KEY)


def test_independent_backup_keeps_only_user_wrapped_key(archive, monkeypatch):
    import base64
    from flops_agent.crypto import aes_gcm_encrypt, aes_gcm_decrypt
    user_key=b"u"*32
    envelope=base64.b64encode(aes_gcm_encrypt(KEY,user_key)).decode("ascii")
    transport(monkeypatch);archive.enable(USER,CONV,key_envelope=envelope);run(body())
    record,=rows(archive)
    assert record["key_envelope"]==envelope
    recovered=aes_gcm_decrypt(base64.b64decode(record["key_envelope"]),user_key)
    assert capture.decrypt_record(record,recovered)[0]
    assert storage.user_wrapped_key_envelope(SECRET) is None
    assert storage.user_wrapped_key_envelope(base64.b64encode(b"synthetic-transport-wire"*20).decode()) is None


def test_parallel_conversations_are_separate_and_purge_blocks_late_start(archive, monkeypatch):
    transport(monkeypatch);archive.enable(USER, CONV)
    archive.enable(USER, "test-second-conversation")
    async def work(cid):
        token=set_active_kconv(KEY)
        try:
            with capture.scope(context(conversation_id=cid)):
                return [x async for x in core.iter_chat_chunks(body(), SECRET, CODEX_BACKEND_CONFIG)]
        finally:clear_active_kconv(token)
    async def go(): await asyncio.gather(work(CONV), work("test-second-conversation"))
    asyncio.run(go());rows(archive)
    assert len(archive.rows(USER, CONV)) == len(archive.rows(USER, "test-second-conversation")) == 1
    record = archive.rows(USER, CONV)[0];record.pop("seq")
    archive.disable(USER, CONV, purge=True)
    assert archive.start(record, capture.build_identity()) == "disabled_or_expired"
    assert archive.rows(USER, CONV) == []


def test_bounded_queue_and_byte_budget():
    writer=capture._Writer()
    writer.thread=SimpleNamespace(is_alive=lambda:True)
    for _ in range(8):assert writer.submit("start", {}, {}, "test-generation", 1)
    assert not writer.submit("start", {}, {}, "test-generation", 1)
    assert writer.jobs.qsize() == 8 and writer.counters("test-generation")["queue_full"] == 1
    writer2=capture._Writer();writer2.thread=SimpleNamespace(is_alive=lambda:True)
    assert not writer2.submit("start", {}, {}, "test-generation", 33*1024*1024)


def test_default_window_lasts_24h_without_renewal_on_read(archive, monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(storage.time, "time", lambda: now)
    control = archive.enable(USER, CONV)
    assert control["expires_at"] == now + 86400
    assert control["max_requests"] == 200
    assert control["max_bytes"] == 128 * 1024 * 1024
    for elapsed in (3600, 86399, 86400, 86401):
        now = control["created_at"] + elapsed
        status = archive.status(USER, CONV)
        assert status["enabled"] is (elapsed < 86400)
        assert status["expires_at"] == control["expires_at"]
    # An explicitly shorter window is still supported.
    short = archive.enable(USER, "test-short-window", seconds=60)
    assert short["expires_at"] == now + 60


def test_owner_api_defaults_limits_ciphertext_export_and_no_product_writes(archive, monkeypatch):
    app=FastAPI();app.include_router(api.router)
    app.dependency_overrides[api.get_current_user_id]=lambda:USER
    monkeypatch.setattr(api,"get_conversation",lambda cid:{"user_id":USER if cid==CONV else "test-other", "encrypted":True})
    monkeypatch.setattr(api.request_log,"FLOPS_DEBUG_LLM_LOGS",False)
    client=TestClient(app);url=f"/api/conversations/{CONV}/request-capture"
    assert client.get(url).json()["enabled"] is False and not archive.path.exists()
    assert client.post(url+"/start",json={"seconds":86401}).status_code==422
    started = client.post(url+"/start",json={}).json()
    assert started["enabled"] is True
    assert started["expires_at"] - started["created_at"] == 86400
    assert started["max_requests"] == 200 and started["max_bytes"] == 128 * 1024 * 1024
    assert client.get("/api/conversations/test-foreign/request-capture").status_code==404
    assert client.post(url+"/stop").json()["enabled"] is False
    assert client.delete(url+"/records").status_code==200
    monkeypatch.setattr(api,"get_conversation",lambda cid:{"user_id":USER,"encrypted":False})
    assert client.post(url+"/start",json={}).status_code==409


def test_summary_context_and_request_counter_refresh(archive, monkeypatch):
    transport(monkeypatch);archive.enable(USER, CONV)
    with capture.scope(context()):
        with capture.summary_scope(redis_key=f"conversation:{USER}:{CONV}",request_id="test-summary",model="test-model"):
            summary=capture._scope.get()
            run(body(),ctx=summary)
    record,=rows(archive)
    assert record["purpose"]=="context_summary" and record["run_id"]=="test-run" and record["step"]==3


def test_completion_wrapper_cleans_context_and_refreshes_retry(archive):
    archive.enable(USER, CONV)
    seen=[]
    class Client:
        @capture.capture_completion
        async def acompletion(self,**kwargs):
            assert capture.CAPTURE_KWARG not in kwargs
            seen.append(capture._scope.get().retry)
            async def stream():
                assert capture._scope.get().retry==2
                yield "synthetic"
            return stream()
    async def go():
        stream=await Client().acompletion(**{capture.CAPTURE_KWARG:lambda:context(retry=2)})
        assert capture._scope.get() is None
        assert await stream.__anext__()=="synthetic"
        assert capture._scope.get() is None
        await asyncio.create_task(stream.aclose())
    asyncio.run(go());assert seen==[2]


def test_seam_retry_records_two_real_attempts_with_stable_identity(archive, monkeypatch):
    import server
    archive.enable(USER, CONV)
    seen=[]
    def handle(request):
        seen.append((request.content,dict(request.headers)))
        if len(seen)==1:return httpx.Response(500,json={"error":{"message":"synthetic transient failure"}})
        return httpx.Response(200,headers={"content-type":"text/event-stream"},
                              content="".join("data: "+json.dumps(e)+"\n\n" for e in terminal()))
    def factory(*args,**kwargs):
        kwargs.pop("proxy",None)
        return REAL_ASYNC_CLIENT(*args,transport=httpx.MockTransport(handle),**kwargs)
    monkeypatch.setattr(core.httpx,"AsyncClient",factory)
    monkeypatch.setattr(server._FlopsLLMStreamClient,"_BACKOFFS",(0,0))
    async def go():
        token=set_active_kconv(KEY)
        try:
            stream=await server._FlopsLLMStreamClient().acompletion(**body(),api_key=SECRET,flops_backend="codex" if HAS_CODEX else "siwc",
                     **{capture.CAPTURE_KWARG:lambda:context()})
            return [c async for c in stream]
        finally:clear_active_kconv(token)
    assert asyncio.run(go())
    records=rows(archive)
    assert len(records)==2 and seen[0]==seen[1]
    assert [r["http_attempt"] for r in records]==[1,2]
    assert records[0]["operation_id"]==records[1]["operation_id"]
    assert records[0]["attempt_id"]!=records[1]["attempt_id"]
    assert [r["outcome"] for r in records]==["error","completed"]


def test_early_close_and_oversize_are_nonblocking(archive, monkeypatch):
    seen=transport(monkeypatch);control=archive.enable(USER,CONV)
    async def go():
        token=set_active_kconv(KEY)
        try:
            with capture.scope(context()):
                payload,_=core.build_responses_payload(body(),CODEX_BACKEND_CONFIG)
                stream=core.iter_responses_events(payload,SECRET,CODEX_BACKEND_CONFIG)
                await stream.__anext__()
                await asyncio.create_task(stream.aclose())
        finally:clear_active_kconv(token)
    asyncio.run(go())
    record,=rows(archive)
    assert record["outcome"]=="closed_early"
    monkeypatch.setattr(capture,"MAX_BODY_BYTES",10)
    assert run(body())
    assert len(seen)==2 and len(rows(archive))==1
    assert capture.counters(control["capture_id"])["body_too_large"]==1


def test_tool_schema_credential_names_do_not_count_as_credential_values(archive,monkeypatch):
    transport(monkeypatch);archive.enable(USER,CONV)
    request=body()
    request["tools"]=[{"type":"function","function":{"name":"synthetic_key_configuration",
        "parameters":{"type":"object","properties":{"api_key":{"type":"string","description":"synthetic schema declaration"}}}}}]
    run(request)
    assert len(rows(archive))==1


def test_credential_values_inside_nested_schemas_and_metadata_are_redacted(archive, monkeypatch):
    seen = transport(monkeypatch)
    archive.enable(USER, CONV)
    request = body()
    request["tools"] = [{"type": "function", "function": {"name": "fixture_schema", "parameters": {
        "type": "object", "properties": {"nested": {"items": {"anyOf": [
            {"properties": {"authorization": {"type": "string", "default": "synthetic-default-secret"}}},
        ]}}},
        "examples": [{"password": "synthetic-example-secret", "status": "ready"}],
    }}}]
    run(request, ctx=context(projection={"client_secret": "synthetic-private-context-secret", "status": "ready"}))
    [record] = rows(archive)
    raw, private = capture.read_record(record, KEY)
    schema = json.loads(raw)["tools"][0]["parameters"]
    declaration = schema["properties"]["nested"]["items"]["anyOf"][0]["properties"]["authorization"]
    assert declaration == {"type": "string", "default": capture._REDACTED}
    assert schema["examples"] == [{"password": capture._REDACTED, "status": "ready"}]
    assert b"synthetic-default-secret" in seen[0][0] and b"synthetic-example-secret" in seen[0][0]
    assert b"synthetic-default-secret" not in raw and b"synthetic-example-secret" not in raw
    assert private["projection"] == {"client_secret": capture._REDACTED, "status": "ready"}
    assert private["context_redactions"] == ["credential_field"]



def test_capture_observer_errors_do_not_fail_provider(archive,monkeypatch):
    transport(monkeypatch);archive.enable(USER,CONV)
    def fail(*args):raise RuntimeError("synthetic observer failure")
    monkeypatch.setattr(capture.Attempt,"event",fail)
    assert run(body())
    # Adapters may exhaust the stream or close it after the terminal event.
    # With a broken observer neither path can claim a completed capture.
    assert rows(archive)[0]["outcome"] in ("closed_early", "stream_closed")


def test_read_only_analysis_returns_differences_without_content():
    import importlib.util
    from pathlib import Path
    path=Path(__file__).resolve().parents[1]/"scripts"/"analyze_request_capture.py"
    spec=importlib.util.spec_from_file_location("capture_analysis_test",path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    a=json.dumps({"instructions":PRIVATE,"input":[{"type":"message","content":"synthetic one"}]}).encode()
    b=json.dumps({"instructions":PRIVATE,"input":[{"type":"message","content":"synthetic two"}]}).encode()
    result=module.compare(a,b)
    assert result["same_sections"]["instructions"] and not result["same_sections"]["input"]
    assert PRIVATE not in json.dumps(result) and "synthetic one" not in json.dumps(result)


@pytest.fixture
def plaintext_owner(monkeypatch):
    # Never use a real owner identity in tests.
    monkeypatch.setattr(storage, "PLAINTEXT_CAPTURE_OWNERS", frozenset({USER}))


@pytest.mark.parametrize("config", [CODEX_BACKEND_CONFIG, SIWC_BACKEND_CONFIG, DEEPSEEK_BACKEND_CONFIG])
def test_plaintext_exact_wire_without_key_and_no_headers(archive, monkeypatch, plaintext_owner, config):
    seen = transport(monkeypatch)
    run(body(), config, key=None)
    assert not archive.path.exists()
    control = archive.enable(USER, CONV)
    def forbidden():
        raise AssertionError("plaintext capture must not request a conversation key")
    monkeypatch.setattr(capture, "get_active_kconv", forbidden)
    assert run(body(), config, key=None)
    record, = rows(archive)
    raw, private = capture.read_record(record)
    assert raw == seen[0][0] == seen[1][0]
    assert seen[0][1] == seen[1][1]
    assert record["encoding"] == storage.PLAINTEXT_ENCODING
    assert record["payload_plaintext"] == raw and record["payload_ciphertext"] == b""
    assert record["context_ciphertext"] == b"" and record["key_envelope"] is None
    assert record["encrypted_bytes"] == 0 and record["stored_bytes"] == len(raw) + len(record["context_plaintext"])
    assert PRIVATE.encode() in raw and SECRET.encode() not in raw
    assert private["wire_encoding"] == "httpx-request-content"
    assert record["input_tokens"] == 4096 and record["cached_tokens"] == 2048
    status = archive.status(USER, CONV)
    assert status["storage_encoding"] == storage.PLAINTEXT_ENCODING and status["requires_conversation_key"] is False
    assert status["expires_at"] == control["expires_at"] and status["max_requests"] == 200
    assert status["max_bytes"] == 128 * 1024 * 1024 and status["recorded"] == 1
    for file in archive.path.parent.iterdir():
        assert file.stat().st_mode & 0o077 == 0
        assert SECRET.encode() not in file.read_bytes() and KEY not in file.read_bytes()
    assert archive.path.parent.stat().st_mode & 0o777 == 0o700
    with archive.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
    with pytest.raises(ValueError):
        capture.read_record({**record, "payload_plaintext": raw + b" "})


def test_plaintext_consent_does_not_change_other_owner_or_enable_scope(archive, monkeypatch, plaintext_owner):
    seen = transport(monkeypatch)
    archive.enable("test-other-owner", CONV)
    run(body(), key=None)  # Our conversation was never enabled.
    run(body(), ctx=context(user_id="test-other-owner"), key=None)
    assert rows(archive) == [] and archive.rows("test-other-owner", CONV) == []
    run(body(), ctx=context(user_id="test-other-owner"))
    capture._writer.jobs.join()
    other, = archive.rows("test-other-owner", CONV)
    assert other["encoding"] == storage.ENCRYPTED_ENCODING
    assert other["payload_plaintext"] is None and capture.read_record(other, KEY)[0] == seen[2][0]
    with pytest.raises(ValueError):
        capture.read_record(other)


@pytest.mark.parametrize("reason", ["expired", "stopped", "capacity", "oversize", "storage"])
def test_plaintext_limits_and_failures_preserve_provider(archive, monkeypatch, plaintext_owner, reason):
    seen = transport(monkeypatch)
    control = archive.enable(USER, CONV, max_bytes=1024 if reason == "capacity" else 128*1024*1024)
    request = body()
    if reason == "expired":
        with archive.connect(write=True) as conn: conn.execute("UPDATE controls SET expires_at=0")
    if reason == "stopped": archive.disable(USER, CONV)
    if reason == "capacity": request["messages"][0]["content"] = PRIVATE * 200
    if reason == "oversize": monkeypatch.setattr(capture, "MAX_BODY_BYTES", 10)
    if reason == "storage":
        def fail(*args): raise sqlite3.OperationalError("synthetic failure")
        monkeypatch.setattr(storage.CaptureStore, "start", fail)
    assert run(request, key=None)
    assert len(seen) == 1 and rows(archive) == []
    if reason == "capacity": assert archive.status(USER, CONV)["last_reason"] == "capacity"
    if reason == "oversize": assert archive.status(USER, CONV)["persistent_skip_counts"] == {"body_too_large": 1}
    if reason == "storage": assert capture.counters(control["capture_id"])["storage_error"] == 1


@pytest.mark.parametrize("secret", [SECRET,
    "flops-diag:v1:" + base64.b64encode(json.dumps({"user_id": USER, "k_conv_b64": base64.b64encode(KEY).decode()}).encode()).decode(),
    "flops-diag:v1:" + base64.b64encode(b'{"k_conv_b64":"' + b'a' * 80).decode(),
    '{"k_conv_b64":"synthetic-not-a-real-key"}'])
def test_plaintext_credential_redaction_is_persistent(archive, monkeypatch, plaintext_owner, secret):
    seen = transport(monkeypatch)
    archive.enable(USER, CONV)
    request = body()
    request["messages"][1]["content"] = secret
    assert run(request, key=None)
    assert secret in json.loads(seen[0][0])["input"][0]["content"][0]["text"]
    [record] = rows(archive)
    capture._writer = capture._Writer()
    raw, private = capture.read_record(record)
    assert secret.encode() not in raw
    assert private["wire_encoding"] == "credential-redacted-json"
    assert archive.status(USER, CONV)["persistent_skip_counts"] == {}
    for file in archive.path.parent.iterdir():
        assert secret.encode() not in file.read_bytes()


def test_uninspectable_body_records_only_fixed_skip_reason(archive):
    control = archive.enable(USER, CONV)
    attempt = capture.Attempt(context(), control, "codex")

    async def inspect():
        token = set_active_kconv(KEY)
        try:
            await attempt.request(httpx.Request("POST", "https://example.invalid", content=b'{"prompt":"top secret","prompt":"normal"}'))
        finally:
            clear_active_kconv(token)

    asyncio.run(inspect())
    assert rows(archive) == []
    assert archive.status(USER, CONV)["persistent_skip_counts"] == {"uninspectable_payload": 1}


def test_diagnostic_marker_and_keyless_descriptor_are_not_credentials(archive, monkeypatch, plaintext_owner):
    transport(monkeypatch); archive.enable(USER, CONV)
    marker = "Document the flops-diag:v1: prefix without any key"
    keyless = "flops-diag:v1:" + base64.b64encode(json.dumps({"schema_version": 1, "user_id": USER, "conv_id": CONV}).encode()).decode()
    for content in (marker, keyless):
        request = body(); request["messages"][1]["content"] = content
        assert run(request, key=None)
    assert len(rows(archive)) == 2


def test_plaintext_owner_api_accepts_unencrypted_conversation_and_exact_export(archive, monkeypatch, plaintext_owner):
    import base64
    app = FastAPI(); app.include_router(api.router)
    app.dependency_overrides[api.get_current_user_id] = lambda: USER
    monkeypatch.setattr(api, "get_conversation", lambda cid: {"user_id": USER if cid == CONV else "test-foreign", "encrypted": False})
    monkeypatch.setattr(api.request_log, "FLOPS_DEBUG_LLM_LOGS", False)
    client = TestClient(app); url = f"/api/conversations/{CONV}/request-capture"
    assert client.get(url).json()["enabled"] is False and not archive.path.exists()
    started = client.post(url + "/start", json={}).json()
    assert started["enabled"] and started["encryption"] == "none"
    assert started["expires_at"] - started["created_at"] == 86400
    assert client.get("/api/conversations/test-foreign/request-capture/records").status_code == 404
    seen = transport(monkeypatch); run(body(), key=None); rows(archive)
    record, = client.get(url + "/records").json()["records"]
    assert record["encoding"] == storage.PLAINTEXT_ENCODING
    assert base64.b64decode(record["payload_plaintext"]) == seen[0][0]
    assert client.post(url + "/stop").json()["enabled"] is False
    assert client.delete(url + "/records").status_code == 200


@pytest.mark.parametrize("legacy_version", [1, 2])
def test_legacy_read_and_lazy_migration_preserve_ciphertext_and_control(archive, monkeypatch, legacy_version):
    from flops_agent.crypto import aes_gcm_encrypt
    transport(monkeypatch); archive.enable(USER, CONV); run(body())
    record, = rows(archive)
    # Freeze actual v1 AAD independently of the implementation/schema constant.
    raw = b'{"instructions":"synthetic legacy","input":[]}'
    aad = lambda part: json.dumps(["flops-request-capture", 1, USER, CONV, record["capture_id"], record["attempt_id"], part],
                                  ensure_ascii=False, separators=(",", ":")).encode()
    cipher = aes_gcm_encrypt(raw, KEY, aad=aad("body"))
    ctx = aes_gcm_encrypt(b'{}', KEY, aad=aad("context"))
    # Recreate the selected legacy schema in the disposable archive.
    with archive.connect(write=True) as conn:
        conn.execute("UPDATE attempts SET payload_ciphertext=?,context_ciphertext=?", (cipher, ctx))
        conn.execute("ALTER TABLE attempts DROP COLUMN agent_scope")
        if legacy_version == 1:
            for name in ("encoding", "payload_plaintext", "context_plaintext", "body_sha256", "stored_bytes"):
                conn.execute("ALTER TABLE attempts DROP COLUMN " + name)
            conn.execute("ALTER TABLE controls DROP COLUMN skip_counts_json")
        conn.execute(f"PRAGMA user_version={legacy_version}")
    before = archive.control(USER, CONV)
    legacy, = archive.rows(USER, CONV)
    assert capture.read_record(legacy, KEY) == (raw, {})
    with archive.connect() as conn: assert conn.execute("PRAGMA user_version").fetchone()[0] == legacy_version
    monkeypatch.setattr(storage, "PLAINTEXT_CAPTURE_OWNERS", frozenset({USER}))
    assert run(body(), key=None)  # Already enabled window, no new start or key.
    old, new = rows(archive)
    assert old["payload_ciphertext"] == cipher and old["context_ciphertext"] == ctx
    assert old["encoding"] == storage.ENCRYPTED_ENCODING and capture.read_record(old, KEY) == (raw, {})
    assert new["encoding"] == storage.PLAINTEXT_ENCODING and capture.read_record(new)[0]
    after = archive.control(USER, CONV)
    for name in ("capture_id", "created_at", "expires_at", "enabled", "max_requests", "max_bytes"):
        assert after[name] == before[name]
    assert after["recorded"] == before["recorded"] + 1
    with archive.connect() as conn: assert conn.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION


def test_analysis_auto_plaintext_skips_legacy_and_never_prints_values(archive, monkeypatch, capsys):
    import importlib.util
    from pathlib import Path
    transport(monkeypatch); archive.enable(USER, CONV); run(body()); rows(archive)
    monkeypatch.setattr(storage, "PLAINTEXT_CAPTURE_OWNERS", frozenset({USER}))
    run(body(), key=None)
    changed = body(); changed["messages"][1]["content"] = "synthetic altered private content"
    run(changed, key=None); rows(archive)
    path = Path(__file__).resolve().parents[1]/"scripts"/"analyze_request_capture.py"
    spec = importlib.util.spec_from_file_location("capture_plain_analysis_test", path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    monkeypatch.setattr(module.sys, "argv", [str(path), "--db", str(archive.path), "--user", USER, "--conversation", CONV])
    module.main(); output = capsys.readouterr().out
    assert PRIVATE not in output and "synthetic altered" not in output and SECRET not in output
    data = [json.loads(line) for line in output.splitlines()]
    assert data[0]["body_analysis"] == "legacy_encrypted_no_key"
    assert "diff" not in data[1] and data[2]["compared_with_seq"] == data[1]["seq"]
    assert data[2]["diff"]["first_input_difference"]["index"] == 0
    assert data[2]["diff"]["first_structural_difference"]["path"].endswith("text")
    unsafe = module.compare(b'{"tools":[{"parameters":{"secret arbitrary name":"one"}}]}',
                            b'{"tools":[{"parameters":{"secret arbitrary name":"two"}}]}')
    assert "secret arbitrary name" not in json.dumps(unsafe)
    initial = {"input": [{"type": "function_call_output", "output": "synthetic old result"}]}
    appended = {"input": [*initial["input"], {"type": "message", "role": "user", "content": "synthetic next turn"}]}
    diff = module.compare(json.dumps(initial).encode(), json.dumps(appended).encode())
    assert diff["old_input_is_exact_prefix"] and diff["first_input_difference"]["index"] == 1
    rewritten = {"input": [{"type": "function_call_output", "output": "synthetic trimmed"}, appended["input"][1]]}
    diff = module.compare(json.dumps(initial).encode(), json.dumps(rewritten).encode())
    assert not diff["old_input_is_exact_prefix"]
    assert diff["first_input_difference"]["difference"]["path"] == "$.input[0].output"
    assert "synthetic old result" not in json.dumps(diff)

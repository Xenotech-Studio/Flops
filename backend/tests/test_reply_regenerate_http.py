"""Real loopback HTTP reply-anchor probe; isolated SQLite copy, no agent calls."""

import os
import json
import socket
import sqlite3
import subprocess
import threading
import time
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from pathlib import Path

import pytest


@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize(
    "mode",
    ["tail", "mixed", "shift", "outbox", "older", "event", "empty", "error-user", "error-reply", "edit-user"]
    + (["copy", "error-copy", "empty-copy"] if os.environ.get("FLOPS_REPLY_METADATA_FIXTURE") else []),
)
@pytest.mark.parametrize("client", ["FlopsWeb", "FlopsDesktop"])
def test_reply_regenerate_http(request, monkeypatch, tmp_path, encrypted, mode, client):
    import redis
    import uvicorn
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    import server
    import infra.sqlite as sql
    from agent.conversation_system.flops_database import FlopsDatabase
    from agent.conversation_system.flops_session import FlopsSession
    from agent.conversation_system.store import save_merged_conversation
    from agent.crypto_system import crypto_context

    r = redis.Redis(
        unix_socket_path=request.config._flops_test_redis_socket, decode_responses=True
    )
    uid = "test-reply-regenerate"
    cid = f"test-reply-{encrypted}-{mode}-{client}"
    key = b"e" * 32 if encrypted else None
    monkeypatch.setattr(crypto_context, "get_active_kconv", lambda: key)
    # Store imports its accessor directly.
    import agent.conversation_system.store as store

    monkeypatch.setattr(store, "get_active_kconv", lambda: key)
    # Fixture metadata boundary: some legacy suite modules replace this reader at
    # collection time with a closure over a different Redis client. Keep this
    # probe on its own Redis; message reads/writes still use the real SQLite path.
    monkeypatch.setattr(
        server.hybrid_store,
        "load_conversation_meta",
        lambda redis, uid, cid: json.loads(
            redis.get(f"conversation:{uid}:{cid}") or "null"
        ),
    )
    db = FlopsDatabase(r)
    db.create_session(cid, owner_id=uid, meta={"encrypted": encrypted})

    def m(mid, role="assistant", **kw):
        return {"_msg_id": mid, "role": role, "content": "fixture " + mid, **kw}

    messages = [
        m("earlier-user", "user"),
        m("earlier-answer", run_id="old"),
        m("trigger", "user", arrival="trigger"),
    ]
    expected = "trigger"
    if mode == "event":
        messages.append(
            m(
                "event",
                "user",
                isMeta=True,
                kind="task_event",
                task_event={"task_id": "same"},
            )
        )
        expected = "event"
    for i in range(70 if mode in {"tail", "error-reply"} else 10):
        messages.append(m(f"answer-{i}", run_id="current"))
        messages.append(m(f"tool-{i}", "tool", tool_call_id=f"call-{i}"))
        if i == 3:
            messages.append(m("injection", "user", arrival="injection"))
            messages.append(
                m(
                    "injected-event",
                    "user",
                    isMeta=True,
                    arrival="injection",
                    kind="task_event",
                    task_event={"task_id": "same"},
                )
            )
    messages.append(m("last-answer", run_id="current"))
    if mode in {"older", "edit-user"}:
        expected = "earlier-user"
    if mode in {"copy", "error-copy", "empty-copy"}:
        # Optional sanitized shape exported read-only from an incident DB copy;
        # fixture content replaces all real text and the owner remains synthetic.
        messages = json.loads(
            Path(os.environ["FLOPS_REPLY_METADATA_FIXTURE"]).read_text()
        )
        expected = next(
            m["_msg_id"]
            for m in reversed(messages)
            if m["role"] == "user"
            and not m.get("isMeta")
            and m.get("arrival") != "injection"
        )
    if mode in {"empty", "error-user"}:
        messages = messages[:3]
    if mode == "empty-copy":
        messages = messages[:next(i for i, row in enumerate(messages) if row["_msg_id"] == expected) + 1]
    expected_reply = next(
        (m["_msg_id"] for m in reversed(messages) if m["role"] == "assistant"), None
    )
    save_merged_conversation(
        r,
        f"conversation:{uid}:{cid}",
        {"id": cid, "user_id": uid, "encrypted": encrypted, "messages": messages},
    )
    with sqlite3.connect(tmp_path / "copy.sqlite") as copy:
        sql.get_conn().backup(copy)
    monkeypatch.setattr(sql, "DB_PATH", tmp_path / "copy.sqlite")
    monkeypatch.setattr(sql, "_local", threading.local())
    assert server.hybrid_store.count_user_turns_before(cid, len(messages)) == sum(
        m["role"] == "user" and not m.get("isMeta") and m.get("arrival") != "injection"
        for m in messages
    )
    started = []
    bodies = []
    projected = []

    async def load(cid, **kw):
        return FlopsSession(
            cid,
            owner_id=uid,
            messages=db.load_messages(cid, owner_id=uid, keys={"k_conv": key}),
            meta=db.load_meta(cid, owner_id=uid),
        )

    def start(session, query, **kw):
        from agent.conversation_system.compress import (
            build_llm_messages_with_context_projection,
        )

        started.append(deepcopy(session.messages))
        projected.append(
            build_llm_messages_with_context_projection(session.messages, session.meta)
        )
        return SimpleNamespace()

    monkeypatch.setattr(server, "redis_client_user", r)
    monkeypatch.setattr(
        server, "_conversation_store", server._RedisConversationStore(r)
    )
    monkeypatch.setattr(
        server, "unwrap_request_keys", lambda **kw: (key, None, None, None)
    )
    monkeypatch.setattr(server, "_chat_v2_get_run", AsyncMock(return_value=None))
    monkeypatch.setattr(server, "apply_flowdoc_auth_meta", lambda *a, **k: None)
    monkeypatch.setattr(server, "apply_client_context_meta", lambda *a, **k: None)
    monkeypatch.setattr(server._conversation_refs, "prepare_refs", lambda *a: ([], {}))
    monkeypatch.setattr(
        server, "runtime", SimpleNamespace(load_session=load, start=start)
    )
    monkeypatch.setattr(
        server, "_sse_response", lambda *a, **k: JSONResponse({"started": True})
    )
    monkeypatch.setattr(server, "_chat_v2_subscribe_stream", lambda *a, **k: None)
    app = FastAPI()

    @app.get("/fixture/history")
    async def get_history():
        rows = db.load_messages(cid, owner_id=uid, keys={"k_conv": key})
        window = rows[-60:] if mode in {"tail", "error-reply"} else rows
        return {
            "messages": window,
            "cid": cid,
            "mode": mode,
            "expected": expected,
            "offset": 9999 if mode == "shift" else 1253,
            "outbox": mode in {"outbox", "copy"},
            "older": mode == "older",
        }

    @app.get("/fixture/canonical")
    async def canonical():
        return db.load_messages(cid, owner_id=uid, keys={"k_conv": key})

    @app.get("/fixture/current/{msg_id}")
    async def current_version(msg_id: str):
        from agent.conversation_system.data import message as message_data
        return {"id": message_data.current_successor(cid, msg_id, owner_id=uid) or msg_id}

    @app.middleware("http")
    async def capture(req, call_next):
        if req.method == "POST":
            bodies.append(await req.json())
        return await call_next(req)

    for route in server.app.routes:
        if getattr(route, "name", "") == "chat_stream":
            app.add_api_route(route.path, route.endpoint, methods=["POST"])
    app.dependency_overrides[server.get_current_user_id] = lambda: uid
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    probe = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    thread = threading.Thread(target=probe.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.time() + 10
        while not probe.started and time.time() < deadline:
            time.sleep(0.01)
        assert probe.started
        env = {
            **os.environ,
            "FLOPS_REPLY_PROBE_URL": f"http://127.0.0.1:{sock.getsockname()[1]}",
        }
        result = subprocess.run(
            [
                "node",
                "--test",
                str(Path.cwd() / client / "scripts/regenerate-retry.test.mjs"),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        stored = db.load_messages(cid, owner_id=uid, keys={"k_conv": key})
        print(
            "REPLY_HTTP_EVIDENCE",
            client,
            encrypted,
            mode,
            result.stdout,
            "STARTED",
            started,
            "STORED",
            stored,
            "PROJECTED",
            projected,
        )
        from agent.conversation_system.data import message as message_data
        # Editing the anchor changes its model-visible content: storage reissues its id.
        current = message_data.current_successor(cid, expected, owner_id=uid) if mode == "edit-user" else expected
        assert current is not None and (mode != "edit-user" or current != expected)
        assert started[-1][-1]["_msg_id"] == current
        assert stored[-1]["_msg_id"] == current
        assert ("fixture edited" if mode == "edit-user" else "fixture " + expected) in projected[-1][-1]["content"]
        assert len(bodies) == (2 if mode in {"older", "edit-user"} else 1)
        if mode in {"empty", "empty-copy", "error-user", "edit-user"}:
            assert bodies[-1]["regenerate_user_message_id"] == expected
        else:
            assert bodies[-1]["regenerate_reply_message_id"] == (
                "earlier-answer" if mode == "older" else expected_reply
            )
        assert "after_user_index" not in bodies[-1]
    finally:
        probe.should_exit = True
        thread.join(10)
        sock.close()
        assert not thread.is_alive()

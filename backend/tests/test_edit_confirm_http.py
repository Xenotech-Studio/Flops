"""Real loopback HTTP edit/consent probe; isolated SQLite copy, no agent calls."""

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
    "scenario", ["historical", "latest", "event", "short_edit", "short_latest"]
)
@pytest.mark.parametrize("client", ["FlopsWeb", "FlopsDesktop"])
def test_edit_confirm_http(request, monkeypatch, tmp_path, encrypted, scenario, client):
    index = 1 if scenario in {"latest", "short_latest"} else 0
    edit = "new" if scenario in {"short_edit", "short_latest"} else "edited new content"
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
    uid = "test-edit-confirm"
    cid = f"test-edit-{encrypted}-{scenario}-{client}"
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
    messages = [
        {
            "role": "user",
            "content": "old content that should never survive an explicit edit of this user turn",
        },
        {"role": "assistant", "content": "old reply"},
        {"role": "user", "content": "later user content"},
        {"role": "assistant", "content": "later reply"},
    ]
    if scenario == "event":
        messages.insert(
            1,
            {
                "role": "user",
                "isMeta": True,
                "kind": "task_event",
                "task_event": {"task_id": "test-task"},
                "content": "task event",
            },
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
        return [
            {**m, "role": "task_event"} if m.get("kind") == "task_event" else m
            for m in rows
        ]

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
            "FLOPS_EDIT_PROBE_URL": f"http://127.0.0.1:{sock.getsockname()[1]}",
            "FLOPS_EDIT_PROBE_CID": cid,
            "FLOPS_EDIT_PROBE_INDEX": str(index),
            "FLOPS_EDIT_PROBE_CONTENT": edit,
            "FLOPS_EDIT_PROBE_TASK": "1" if scenario == "event" else "0",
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
            "HTTP_EVIDENCE",
            client,
            encrypted,
            index,
            result.stdout,
            "STARTED",
            started,
            "STORED",
            stored,
            "PROJECTED",
            projected,
        )
        assert started
        expected = "task event" if scenario == "event" else edit
        if scenario != "event":
            assert bodies[-1]["message"] == expected
        assert stored[-1]["content"] == expected
        assert started[-1][-1]["content"] == expected
        assert expected in projected[-1][-1]["content"]
        # The explicit edit marker is in-memory only, never an API/storage field.
        assert all("_content_is_replacement" not in m for m in stored)
        assert "_content_is_replacement" not in str(
            sql.get_conn()
            .execute("SELECT metadata_json FROM messages WHERE conversation_id = ?", (cid,))
            .fetchall()
        )
        assert len(bodies) == (1 if index == 1 else 2)
    finally:
        probe.should_exit = True
        thread.join(10)
        sock.close()
        assert not thread.is_alive()

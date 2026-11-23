"""Exact event anchors and real endpoint consent replay (temporary DB/Redis only)."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from flops_agent.entities.session import MessageNotFound, TruncationNeedsConsent

from agent.conversation_system.flops_session import FlopsSession, AmbiguousTaskEvent
from agent.conversation_system.request_intent import parse_chat_request


def message(mid, role="assistant", **extra):
    return {"_msg_id": mid, "role": role, "content": mid, **extra}


def event(mid, task="same"):
    return message(mid, "user", isMeta=True, kind="task_event", task_event={"task_id": task})


def history():
    return [message("u0", "user"), event("older"), message("a0"), event("selected"),
            message("meta", "user", isMeta=True), message("injected", "user", arrival="injection"),
            message("u1", "user"), message("a1")]


def test_exact_anchor_consent_counts_actual_tail_and_retry_is_stable():
    session = FlopsSession("c", messages=history())
    before = deepcopy(session.messages)
    with pytest.raises(TruncationNeedsConsent) as exc:
        session.rewind_to_task_event(message_id="selected")
    assert exc.value.dropped_user_messages == 1
    assert exc.value.dropped == 4
    assert session.messages == before
    session.rewind_to_task_event(message_id="selected", consent=True)
    assert session.messages == before[:4]


def test_legacy_task_requires_unique_match_even_with_consent():
    session = FlopsSession("c", messages=history())
    with pytest.raises(AmbiguousTaskEvent, match="多条后台提醒"):
        session.rewind_to_task_event(task_id="same", consent=True)
    assert session.messages == history()


def test_legacy_unique_task_uses_exact_boundary_including_adjacent_meta():
    session = FlopsSession("c", messages=[event("e"), message("meta", "user", isMeta=True), message("a")])
    session.rewind_to_task_event(task_id="same")
    assert session.messages == [event("e")]


@pytest.mark.parametrize("anchor", ["missing", "foreign-conversation-id", "u0", "meta"])
def test_invalid_or_non_event_id_never_falls_back(anchor):
    session = FlopsSession("c", messages=history())
    with pytest.raises(MessageNotFound):
        session.rewind_to_task_event(message_id=anchor, consent=True)
    assert session.messages == history()


def test_event_already_last_needs_no_truncation_or_consent(monkeypatch):
    session = FlopsSession("c", messages=[message("u", "user"), event("e")])
    def forbidden(*args, **kwargs):
        pytest.fail("last event must not truncate")
    monkeypatch.setattr(session, "truncate_before", forbidden)
    assert session.rewind_to_task_event(message_id="e") == 0


@pytest.mark.parametrize("extra", [
    {"after_user_index": 0}, {"regenerate_after_task_id": "same"}, {"regenerate": False},
])
def test_request_rejects_mixed_or_non_regenerate_event_anchors(extra):
    request = parse_chat_request({"regenerate": True, "regenerate_after_message_id": "selected", **extra}, device_header=None)
    with pytest.raises(HTTPException) as exc:
        request.validate()
    assert exc.value.status_code == 400


@pytest.mark.parametrize("flag", ["confirm_non_latest_regenerate", "force_truncate"])
def test_request_parses_exact_anchor_and_confirmation_aliases(flag):
    request = parse_chat_request({"regenerate": True, "regenerate_after_message_id": " selected ",
                                  "after_user_index": None, flag: True}, device_header=None)
    request.validate()
    assert request.regenerate_after_message_id == "selected"
    assert request.confirm_truncate


@pytest.fixture
def endpoint(monkeypatch):
    """Use real routing logic; stub transport, execution and persistence, never start a run."""
    import server
    session = FlopsSession("test-event-conv", owner_id="test-event-user", messages=history(),
                           meta={"id": "test-event-conv", "user_id": "test-event-user", "encrypted": False})
    redis = SimpleNamespace(get=lambda *args: '{"encrypted":false}', llen=lambda *args: 0,
                            delete=lambda *args: 0, exists=lambda *args: True)
    monkeypatch.setattr(server, "redis_client_user", redis)
    monkeypatch.setattr(server, "unwrap_request_keys", lambda **kw: (None, None, None, None))
    monkeypatch.setattr(server, "_chat_v2_get_run", AsyncMock(return_value=None))
    monkeypatch.setattr(server, "apply_flowdoc_auth_meta", lambda *args, **kw: None)
    monkeypatch.setattr(server, "apply_client_context_meta", lambda *args, **kw: None)
    monkeypatch.setattr(server._conversation_refs, "prepare_refs", lambda *args: ([], {}))
    persisted, started = [], []
    monkeypatch.setattr(server, "persist_rewound_history", lambda s, *args, **kw: persisted.append(deepcopy(s.messages)))
    def start(s, query, **kw):
        started.append(deepcopy(s.messages))
        return SimpleNamespace()
    monkeypatch.setattr(server, "runtime", SimpleNamespace(load_session=AsyncMock(return_value=session), start=start))
    monkeypatch.setattr(server, "_sse_response", lambda stream, **kw: "started")
    monkeypatch.setattr(server, "_chat_v2_subscribe_stream", lambda *args, **kw: None)
    def send(body):
        return asyncio.run(server.chat_stream("test-event-conv", deepcopy(body), None, "test-event-user", "test-device"))
    return SimpleNamespace(send=send, session=session, persisted=persisted, started=started)


def test_endpoint_409_confirm_replays_exact_message_id(endpoint):
    body = {"regenerate": True, "regenerate_after_message_id": "selected"}
    with pytest.raises(HTTPException) as exc:
        endpoint.send(body)
    assert exc.value.status_code == 409
    assert exc.value.detail["regenerate_after_message_id"] == "selected"
    assert exc.value.detail["messages_to_drop"] == 4
    assert exc.value.detail["user_messages_to_drop"] == 1
    assert not endpoint.persisted and not endpoint.started
    assert endpoint.session.messages == history()
    assert endpoint.send({**body, "confirm_non_latest_regenerate": True}) == "started"
    assert endpoint.persisted == [history()[:4]]
    assert endpoint.started == [history()[:4]]


@pytest.mark.parametrize("anchor", ["missing", "foreign-conversation-id", "u0"])
def test_endpoint_invalid_id_is_404_without_mutation(endpoint, anchor):
    with pytest.raises(HTTPException) as exc:
        endpoint.send({"regenerate": True, "regenerate_after_message_id": anchor})
    assert exc.value.status_code == 404
    assert not endpoint.persisted and not endpoint.started
    assert endpoint.session.messages == history()


def test_endpoint_ambiguous_legacy_task_returns_readable_error(endpoint):
    with pytest.raises(HTTPException) as exc:
        endpoint.send({"regenerate": True, "regenerate_after_task_id": "same", "confirm_non_latest_regenerate": True})
    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "ambiguous_task_event"
    assert "多条后台提醒" in exc.value.detail["message"]
    assert not endpoint.persisted and not endpoint.started


def test_endpoint_anchorless_regenerate_after_task_event_keeps_event(endpoint):
    endpoint.session.messages[:] = [
        message("u0", "user"),
        message("a0"),
        event("e1", task="t1"),
        message("a1"),
    ]
    assert endpoint.send({"regenerate": True}) == "started"
    assert [m["_msg_id"] for m in endpoint.persisted[-1]] == ["u0", "a0", "e1"]
    assert [m["_msg_id"] for m in endpoint.started[-1]] == ["u0", "a0", "e1"]


@pytest.mark.parametrize("encrypted", [False, True])
def test_desktop_core_proxy_preserves_bg_task_and_normal_regenerate_end_to_end(
    request, monkeypatch, encrypted
):
    """End-to-end Desktop Core (RuntimeService + ClientRemote) -> server chat_stream -> SQLite."""
    import json
    import socket
    import threading
    import time
    import uuid
    from pathlib import Path
    import redis
    import uvicorn
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    import server
    from agent.conversation_system import task_events
    from agent.conversation_system.flops_database import FlopsDatabase
    from agent.conversation_system.store import push_pending_task_event, save_merged_conversation
    from agent.crypto_system import crypto_context
    import agent.conversation_system.store as conv_store

    desktop = Path(__file__).resolve().parents[2] / "FlopsDesktop"
    monkeypatch.syspath_prepend(str(desktop))
    monkeypatch.setenv("NO_PROXY", "*")
    from python_core.client.remote import ClientRemote
    from python_core.shared.config import RuntimeErrorResponse
    from python_core.shared.service.runtime_service import RuntimeService

    r = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket, decode_responses=True)
    uid = "test-desktop-core-regen"
    cid = f"test-desktop-core-regen-{encrypted}-{uuid.uuid4().hex}"
    key = b"d" * 32 if encrypted else None
    monkeypatch.setattr(crypto_context, "get_active_kconv", lambda: key)
    monkeypatch.setattr(conv_store, "get_active_kconv", lambda: key)
    monkeypatch.setattr(task_events.redis_clients, "redis_client_user", r)
    monkeypatch.setattr(
        server.hybrid_store,
        "load_conversation_meta",
        lambda _r, _u, _c: json.loads(r.get(f"conversation:{_u}:{_c}") or "null"),
    )
    db = FlopsDatabase(r)
    db.create_session(cid, owner_id=uid, meta={"encrypted": encrypted})

    base_history = [
        {"_msg_id": "u0", "role": "user", "content": "start task", "arrival": "trigger"},
        {"_msg_id": "a0", "role": "assistant", "content": "task started", "run_id": "r0"},
        {
            "_msg_id": "e1",
            "role": "user",
            "isMeta": True,
            "kind": "task_event",
            "arrival": "trigger",
            "task_event": {"task_id": "t1", "status": "exited", "exit_code": 0},
            "content": "【后台任务完成】t1",
        },
        {"_msg_id": "a1", "role": "assistant", "content": "task 1 done", "run_id": "r1"},
    ]

    def reset_history(rows):
        save_merged_conversation(
            r,
            f"conversation:{uid}:{cid}",
            {"id": cid, "user_id": uid, "encrypted": encrypted, "messages": deepcopy(rows)},
        )

    reset_history(base_history)

    captured_bodies = []
    started = []

    async def load(cid_, **kw):
        return FlopsSession(
            cid_,
            owner_id=uid,
            messages=db.load_messages(cid_, owner_id=uid, keys={"k_conv": key}),
            meta=db.load_meta(cid_, owner_id=uid),
        )

    def start(session, query, **kw):
        started.append(deepcopy(session.messages))
        return SimpleNamespace()

    monkeypatch.setattr(server, "redis_client_user", r)
    monkeypatch.setattr(server, "_conversation_store", server._RedisConversationStore(r))
    monkeypatch.setattr(server, "unwrap_request_keys", lambda **kw: (key, None, None, None))
    monkeypatch.setattr(server, "_chat_v2_get_run", AsyncMock(return_value=None))
    monkeypatch.setattr(server, "apply_flowdoc_auth_meta", lambda *a, **k: None)
    monkeypatch.setattr(server, "apply_client_context_meta", lambda *a, **k: None)
    monkeypatch.setattr(server._conversation_refs, "prepare_refs", lambda *a: ([], {}))
    monkeypatch.setattr(server, "runtime", SimpleNamespace(load_session=load, start=start))
    monkeypatch.setattr(server, "_sse_response", lambda *a, **k: JSONResponse({"started": True}))
    monkeypatch.setattr(server, "_chat_v2_subscribe_stream", lambda *a, **k: None)

    app = FastAPI()

    @app.middleware("http")
    async def capture(req, call_next):
        if req.method == "POST":
            captured_bodies.append(await req.json())
        return await call_next(req)

    for route in server.app.routes:
        if getattr(route, "name", "") == "chat_stream":
            app.add_api_route(route.path, route.endpoint, methods=["POST"])
    app.dependency_overrides[server.get_current_user_id] = lambda: uid

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    probe = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    thread = threading.Thread(target=probe.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()

    svc = RuntimeService.__new__(RuntimeService)
    sess = SimpleNamespace(
        user_id=uid, server_base_url=f"http://127.0.0.1:{port}", access_token="test", device_id="probe"
    )
    svc._load_session_or_raise = lambda: sess
    svc._resolve_kconv_for_conv = lambda *a: None
    svc._resolve_kagent_for_conv = lambda *a: None
    svc._resolve_flops_ref_keys = lambda *a: {}
    svc.client_remote = ClientRemote()

    try:
        deadline = time.time() + 10
        while not probe.started and time.time() < deadline:
            time.sleep(0.01)
        assert probe.started

        # 1. Clicking "重新回复" on assistant reply a1 under background task completion e1
        _, _, evs = svc.prepare_chat_stream(
            {"conversation_id": cid, "regenerate": True, "regenerate_reply_message_id": "a1"}
        )
        list(evs)
        assert captured_bodies[-1]["regenerate_reply_message_id"] == "a1"
        assert [m["_msg_id"] for m in db.load_messages(cid, owner_id=uid, keys={"k_conv": key})] == ["u0", "a0", "e1"]
        assert [m["_msg_id"] for m in started[-1]] == ["u0", "a0", "e1"]

        # 2. Clicking "重新处理" on background task completion e1 directly
        reset_history(base_history)
        _, _, evs = svc.prepare_chat_stream(
            {"conversation_id": cid, "regenerate": True, "regenerate_after_message_id": "e1"}
        )
        list(evs)
        assert captured_bodies[-1]["regenerate_after_message_id"] == "e1"
        assert [m["_msg_id"] for m in db.load_messages(cid, owner_id=uid, keys={"k_conv": key})] == ["u0", "a0", "e1"]

        # 3. Concurrent background task notification arriving right as regenerate runs is preserved
        push_pending_task_event(
            r, uid, cid, {"task_id": "t2", "status": "exited", "exit_code": 0, "observed_at": "2026-11-23T10:00:00Z"}
        )
        live_msgs = db.load_messages(cid, owner_id=uid, keys={"k_conv": key})
        live_meta = db.load_meta(cid, owner_id=uid)
        task_events.drain_task_events_at_chat_entry(
            user_id=uid, conversation_id=cid, messages=live_msgs, meta=live_meta,
            store=server._conversation_store, resume_user_interaction=False,
            background_trigger=False, log_prefix=lambda: "",
        )
        refreshed = db.load_messages(cid, owner_id=uid, keys={"k_conv": key})
        assert [m["_msg_id"] for m in refreshed[:3]] == ["u0", "a0", "e1"]
        assert refreshed[3]["kind"] == "task_event"
        assert refreshed[3]["task_event"]["task_id"] == "t2"

        # 4. Normal older assistant reply triggers 409 confirmation and rewinds to nu0 (never nu1)
        normal_history = [
            {"_msg_id": "nu0", "role": "user", "content": "first", "arrival": "trigger"},
            {"_msg_id": "na0", "role": "assistant", "content": "first reply", "run_id": "nr0"},
            {"_msg_id": "nu1", "role": "user", "content": "second", "arrival": "trigger"},
            {"_msg_id": "na1", "role": "assistant", "content": "second reply", "run_id": "nr1"},
        ]
        reset_history(normal_history)
        with pytest.raises(RuntimeErrorResponse) as exc:
            _, _, evs = svc.prepare_chat_stream(
                {"conversation_id": cid, "regenerate": True, "regenerate_reply_message_id": "na0"}
            )
            list(evs)
        assert exc.value.status_code == 409
        assert exc.value.detail_obj["regenerate_reply_message_id"] == "na0"
        assert [m["_msg_id"] for m in db.load_messages(cid, owner_id=uid, keys={"k_conv": key})] == ["nu0", "na0", "nu1", "na1"]

        _, _, evs = svc.prepare_chat_stream(
            {
                "conversation_id": cid,
                "regenerate": True,
                "regenerate_reply_message_id": "na0",
                "confirm_non_latest_regenerate": True,
            }
        )
        list(evs)
        assert [m["_msg_id"] for m in db.load_messages(cid, owner_id=uid, keys={"k_conv": key})] == ["nu0"]
    finally:
        probe.should_exit = True
        thread.join(10)
        sock.close()
        assert not thread.is_alive()


"""Isolated tests for server terminal snapshot reconciliation, multi-client consistency,
reactivation routing (reopen_from / require_cwd / shared_dispatch), and real-PTY E2E."""

from __future__ import annotations

import asyncio
import base64
from collections import deque
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Dict, List
import uuid

from fastapi.testclient import TestClient
import pytest
import redis
from starlette.websockets import WebSocketDisconnect

import server as srv
from infra import redis_clients


@pytest.fixture(autouse=True)
def _reset_terminal_route_globals(monkeypatch: pytest.MonkeyPatch):
    """Give each test a fresh asyncio.Lock and empty route table so prior asyncio.run() loops never poison TestClient."""
    monkeypatch.setattr(srv, "_terminal_routes_lock", asyncio.Lock())
    srv._terminal_routes.clear()
    yield
    srv._terminal_routes.clear()


def _run(coro):
    return asyncio.run(coro)


def _drain_queue(q: "asyncio.Queue[str]") -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    while not q.empty():
        out.append(json.loads(q.get_nowait()))
    return out


def test_term_snapshot_core_restart_reconciles_all_connected_clients_without_zombie(monkeypatch):
    async def scenario():
        tid = "aaaa1111bbbb2222cccc3333"
        q1: "asyncio.Queue[str]" = asyncio.Queue(maxsize=32)
        q2: "asyncio.Queue[str]" = asyncio.Queue(maxsize=32)
        c1 = {"ws": object(), "queue": q1, "attach_only": False, "cols": 80, "rows": 24}
        c2 = {"ws": object(), "queue": q2, "attach_only": True, "cols": 100, "rows": 30}

        sent_to_exec: List[Dict[str, Any]] = []

        async def fake_send_to_exec(uid: str, did: str, payload: Dict[str, Any]) -> bool:
            sent_to_exec.append({"uid": uid, "did": did, "payload": payload})
            return True

        monkeypatch.setattr(srv, "_terminal_send_to_executor", fake_send_to_exec)
        async with srv._terminal_routes_lock:
            srv._terminal_routes.clear()
            srv._terminal_routes[tid] = {
                "user_id": "u1",
                "device_id": "d1",
                "owner": "u1",
                "raw_device_id": "d1",
                "shared_dispatch": False,
                "established": True,
                "cols": 80,
                "rows": 24,
                "clients": [c1, c2],
                "pending": deque(),
                "await_output": None,
            }

        try:
            # Core restarts and reconnects with empty live_term_ids
            await srv._terminal_reconcile_snapshot("u1", "d1", {"type": "term_snapshot", "live_term_ids": []})
            assert len(sent_to_exec) == 1
            probe = sent_to_exec[0]["payload"]
            assert probe["type"] == "term_open"
            assert probe["term_id"] == tid
            assert probe["attach_only"] is True
            assert probe["actor_user_id"] == "u1"
            assert probe["shared_dispatch"] is False

            # Core replies with session_gone + validated last_cwd -> MUST broadcast to BOTH clients
            await srv._terminal_forward_to_client(
                "u1",
                "d1",
                {
                    "type": "term_error",
                    "term_id": tid,
                    "code": "session_gone",
                    "error": "terminal session has ended",
                    "cwd_status": "valid",
                    "last_cwd": "/tmp/project",
                },
            )
            m1 = _drain_queue(q1)
            m2 = _drain_queue(q2)
            assert len(m1) == 1 and m1[0]["code"] == "session_gone" and m1[0]["last_cwd"] == "/tmp/project"
            assert len(m2) == 1 and m2[0]["code"] == "session_gone" and m2[0]["last_cwd"] == "/tmp/project"
        finally:
            async with srv._terminal_routes_lock:
                srv._terminal_routes.clear()

    _run(scenario())


def test_term_snapshot_brief_disconnect_preserves_live_session_and_does_not_kill_inflight_create(monkeypatch):
    async def scenario():
        live_tid = "1111aaaa2222bbbb3333cccc"
        new_tid = "9999aaaa2222bbbb3333cccc"
        q_live: "asyncio.Queue[str]" = asyncio.Queue(maxsize=32)
        q_new: "asyncio.Queue[str]" = asyncio.Queue(maxsize=32)
        c_live = {"ws": object(), "queue": q_live, "attach_only": False, "cols": 90, "rows": 28}
        c_new = {
            "ws": object(),
            "queue": q_new,
            "attach_only": False,
            "cols": 80,
            "rows": 24,
            "sent_conn_id": "conn-1",
            "open_payload": {"type": "term_open", "term_id": new_tid, "cols": 80, "rows": 24},
        }

        sent_to_exec: List[Dict[str, Any]] = []

        async def fake_send_to_exec(uid: str, did: str, payload: Dict[str, Any]) -> bool:
            sent_to_exec.append(payload)
            return True

        monkeypatch.setattr(srv, "_terminal_send_to_executor", fake_send_to_exec)
        async with srv._terminal_routes_lock:
            srv._terminal_routes.clear()
            srv._terminal_routes[live_tid] = {
                "user_id": "u1",
                "device_id": "d1",
                "owner": "u1",
                "raw_device_id": "d1",
                "shared_dispatch": False,
                "owner_scope": "owner",
                "established": True,
                "cols": 90,
                "rows": 28,
                "clients": [c_live],
                "pending": deque(),
                "await_output": None,
            }
            # Brand-new terminal creation in flight on same conn_id (not yet established, attach_only=False)
            srv._terminal_routes[new_tid] = {
                "user_id": "u1",
                "device_id": "d1",
                "owner": "u1",
                "raw_device_id": "d1",
                "shared_dispatch": False,
                "owner_scope": "owner",
                "established": False,
                "cols": 80,
                "rows": 24,
                "clients": [c_new],
                "pending": deque([c_new]),
                "await_output": None,
            }

        try:
            # Core sends snapshot on same conn_id="conn-1": live_tid gets replay probe; new_tid in flight NOT killed
            await srv._terminal_reconcile_snapshot(
                "u1", "d1", {"type": "term_snapshot", "live_term_ids": [live_tid]}, conn_id="conn-1"
            )
            assert [p["term_id"] for p in sent_to_exec] == [live_tid]
            assert sent_to_exec[0]["attach_only"] is True
            assert _drain_queue(q_live) == []
            assert _drain_queue(q_new) == []

            # Half-open drop: Core reconnects with NEW conn_id="conn-2", losing new_tid's initial term_open
            sent_to_exec.clear()
            await srv._terminal_reconcile_snapshot(
                "u1", "d1", {"type": "term_snapshot", "live_term_ids": [live_tid]}, conn_id="conn-2"
            )
            by_tid = {p["term_id"]: p for p in sent_to_exec}
            assert set(by_tid.keys()) == {live_tid, new_tid}
            assert by_tid[new_tid]["type"] == "term_open"
            assert c_new["sent_conn_id"] == "conn-2"
        finally:
            async with srv._terminal_routes_lock:
                srv._terminal_routes.clear()

    _run(scenario())


def test_multiclient_session_gone_unicast_while_creator_pending_and_empty_replay_does_not_swallow_output():
    async def scenario():
        tid = "dddd1111eeee2222ffff3333"
        q_creator: "asyncio.Queue[str]" = asyncio.Queue(maxsize=32)
        q_attach: "asyncio.Queue[str]" = asyncio.Queue(maxsize=32)
        c_creator = {"ws": object(), "queue": q_creator, "attach_only": False, "cols": 80, "rows": 24, "authorized": False}
        c_attach = {"ws": object(), "queue": q_attach, "attach_only": True, "cols": 80, "rows": 24, "authorized": False}

        async with srv._terminal_routes_lock:
            srv._terminal_routes.clear()
            srv._terminal_routes[tid] = {
                "user_id": "u1",
                "device_id": "d1",
                "owner": "u1",
                "raw_device_id": "d1",
                "shared_dispatch": False,
                "owner_scope": "owner",
                "established": False,
                "cols": 80,
                "rows": 24,
                "clients": [c_creator, c_attach],
                "pending": deque([c_attach, c_creator]),
                "await_output": None,
            }

        try:
            # 1) Attach-only racer receives session_gone while creator is still pending -> ONLY c_attach gets it!
            await srv._terminal_forward_to_client(
                "u1",
                "d1",
                {"type": "term_error", "term_id": tid, "code": "session_gone", "cwd_status": "missing"},
            )
            assert _drain_queue(q_creator) == [], "In-flight creator MUST NOT be killed by attach_only racer's session_gone"
            assert len(_drain_queue(q_attach)) == 1

            # 2) Empty scrollback replay (replay=True, has_replay_output=False) MUST NOT set await_output
            async with srv._terminal_routes_lock:
                srv._terminal_routes[tid]["established"] = True
                srv._terminal_routes[tid]["pending"] = deque([c_attach])
            await srv._terminal_forward_to_client(
                "u1",
                "d1",
                {"type": "term_ready", "term_id": tid, "replay": True, "has_replay_output": False, "owner_scope": "owner"},
            )
            assert srv._terminal_routes[tid]["await_output"] is None
            # Next live output reaches BOTH clients!
            _drain_queue(q_creator)
            _drain_queue(q_attach)
            await srv._terminal_forward_to_client(
                "u1",
                "d1",
                {"type": "term_output", "term_id": tid, "data_b64": base64.b64encode(b"live!").decode()},
            )
            assert len(_drain_queue(q_creator)) == 1
            assert len(_drain_queue(q_attach)) == 1
        finally:
            async with srv._terminal_routes_lock:
                srv._terminal_routes.clear()

    _run(scenario())


def test_multiclient_session_gone_broadcast_and_cwd_required_unicast():
    async def scenario():
        tid = "dddd1111eeee2222ffff3333"
        q1: "asyncio.Queue[str]" = asyncio.Queue(maxsize=32)
        q2: "asyncio.Queue[str]" = asyncio.Queue(maxsize=32)
        c1 = {"ws": object(), "queue": q1, "attach_only": False, "cols": 80, "rows": 24}
        c2 = {"ws": object(), "queue": q2, "attach_only": True, "cols": 80, "rows": 24}

        async with srv._terminal_routes_lock:
            srv._terminal_routes.clear()
            srv._terminal_routes[tid] = {
                "user_id": "u1",
                "device_id": "d1",
                "owner": "u1",
                "raw_device_id": "d1",
                "shared_dispatch": False,
                "established": False,
                "cols": 80,
                "rows": 24,
                "clients": [c1, c2],
                "pending": deque([c2]),
                "await_output": None,
            }

        try:
            # cwd_required only goes to pending[0] (c2)
            await srv._terminal_forward_to_client(
                "u1",
                "d1",
                {"type": "term_error", "term_id": tid, "code": "cwd_required", "cwd_status": "missing", "error": "need cwd"},
            )
            assert _drain_queue(q1) == []
            m2 = _drain_queue(q2)
            assert len(m2) == 1 and m2[0]["code"] == "cwd_required"

            # session_gone broadcasts to BOTH c1 and c2
            async with srv._terminal_routes_lock:
                srv._terminal_routes[tid]["pending"].append(c2)
            await srv._terminal_forward_to_client(
                "u1",
                "d1",
                {"type": "term_error", "term_id": tid, "code": "session_gone", "cwd_status": "valid", "last_cwd": "/tmp/x"},
            )
            assert len(_drain_queue(q1)) == 1
            assert len(_drain_queue(q2)) == 1
        finally:
            async with srv._terminal_routes_lock:
                srv._terminal_routes.clear()

    _run(scenario())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Real Linux PTY end-to-end test")
def test_isolated_real_pty_end_to_end_core_restart_and_reactivate(monkeypatch):
    """Non-destructive E2E wiring real TerminalManager + real POSIX PTY + Server relay routes."""
    desktop_root = str(Path(__file__).resolve().parents[2] / "FlopsDesktop")
    if desktop_root not in sys.path:
        sys.path.insert(0, desktop_root)
    from python_core.executor.terminal import TerminalManager

    async def scenario():
        with tempfile.TemporaryDirectory(prefix="flops_e2e_term_") as td:
            root = Path(td).resolve()
            ws = root / "ws"
            dir_a = ws / "a"
            dir_b = ws / "b"
            ws.mkdir()
            dir_a.mkdir()
            dir_b.mkdir()
            db_path = root / "terminal_cwd.db"

            loop = asyncio.get_running_loop()
            active_mgr: List[TerminalManager] = []

            def dispatch_from_core(payload: Dict[str, Any]) -> None:
                mtype = payload.get("type")
                if mtype == "term_snapshot":
                    asyncio.run_coroutine_threadsafe(
                        srv._terminal_reconcile_snapshot("u_e2e", "d_e2e", payload), loop
                    )
                elif isinstance(mtype, str) and mtype.startswith("term_"):
                    asyncio.run_coroutine_threadsafe(
                        srv._terminal_forward_to_client("u_e2e", "d_e2e", payload), loop
                    )

            async def send_to_core(_uid: str, _did: str, payload: Dict[str, Any]) -> bool:
                if not active_mgr:
                    return False
                active_mgr[0].handle_message(payload)
                return True

            monkeypatch.setattr(srv, "_terminal_send_to_executor", send_to_core)

            mgr1 = TerminalManager()
            mgr1.configure(default_cwd=str(ws), device_id="d_e2e", path_policy=lambda: (ws, False), state_db_path=db_path)
            active_mgr.append(mgr1)
            mgr1.bind_ws_sender(dispatch_from_core)

            tid1 = "e2e111112222333344445555"
            tid2 = "e2e999992222333344445555"
            q1: "asyncio.Queue[str]" = asyncio.Queue(maxsize=256)
            q2: "asyncio.Queue[str]" = asyncio.Queue(maxsize=256)
            c1 = {"ws": object(), "queue": q1, "attach_only": False, "cols": 80, "rows": 24}
            c2 = {"ws": object(), "queue": q2, "attach_only": True, "cols": 80, "rows": 24}

            async with srv._terminal_routes_lock:
                srv._terminal_routes.clear()
                srv._terminal_routes[tid1] = {
                    "user_id": "u_e2e",
                    "device_id": "d_e2e",
                    "owner": "u_e2e",
                    "raw_device_id": "d_e2e",
                    "shared_dispatch": False,
                    "established": False,
                    "cols": 80,
                    "rows": 24,
                    "clients": [c1, c2],
                    "pending": deque([c1]),
                    "await_output": None,
                }

            mgr2 = None
            try:
                # 1. Open terminal in dir_a
                await send_to_core("u_e2e", "d_e2e", {"type": "term_open", "term_id": tid1, "cwd": str(dir_a), "cols": 80, "rows": 24})
                await asyncio.sleep(0.2)
                m1 = _drain_queue(q1)
                assert any(m.get("type") == "term_ready" and m.get("cwd") == str(dir_a) for m in m1)

                # 2. cd to dir_b inside real shell
                cmd = f"cd {dir_b}\n".encode()
                await send_to_core("u_e2e", "d_e2e", {"type": "term_input", "term_id": tid1, "data_b64": base64.b64encode(cmd).decode()})
                deadline = time.time() + 2.5
                while time.time() < deadline:
                    rec = mgr1._cwd_store.get(device_id="d_e2e", term_id=tid1, owner_scope="owner")
                    if rec and rec["last_cwd"] == str(dir_b):
                        break
                    await asyncio.sleep(0.05)
                assert mgr1._cwd_store.get(device_id="d_e2e", term_id=tid1, owner_scope="owner")["last_cwd"] == str(dir_b)

                # 3. Brief disconnect & reconnect (Core NOT restarted) -> no session_gone!
                _drain_queue(q1)
                _drain_queue(q2)
                mgr1.bind_ws_sender(None)
                mgr1.bind_ws_sender(dispatch_from_core)
                await asyncio.sleep(0.25)
                m1_after_blip = _drain_queue(q1)
                m2_after_blip = _drain_queue(q2)
                assert not any(m.get("code") == "session_gone" for m in m1_after_blip + m2_after_blip)
                assert any(m.get("type") == "term_ready" and m.get("replay") is True for m in m1_after_blip)

                # 4. Simulate Core crash/restart while BOTH clients stay connected!
                mgr1.bind_ws_sender(None)
                mgr1.shutdown()
                active_mgr.clear()
                await asyncio.sleep(0.15)
                if mgr1._cwd_store:
                    mgr1._cwd_store.close()

                mgr2 = TerminalManager()
                mgr2.configure(default_cwd=str(ws), device_id="d_e2e", path_policy=lambda: (ws, False), state_db_path=db_path)
                active_mgr.append(mgr2)
                mgr2.bind_ws_sender(dispatch_from_core)
                await asyncio.sleep(0.25)

                # BOTH connected clients immediately get session_gone + last_cwd == dir_b (no zombie!)
                g1 = [m for m in _drain_queue(q1) if m.get("code") == "session_gone"]
                g2 = [m for m in _drain_queue(q2) if m.get("code") == "session_gone"]
                assert len(g1) == 1 and g1[0]["cwd_status"] == "valid" and g1[0]["last_cwd"] == str(dir_b)
                assert len(g2) == 1 and g2[0]["cwd_status"] == "valid" and g2[0]["last_cwd"] == str(dir_b)

                # 5. User clicks Reactivate -> new term_id tid2 with reopen_from=tid1, require_cwd=True
                q_new: "asyncio.Queue[str]" = asyncio.Queue(maxsize=256)
                c_new = {"ws": object(), "queue": q_new, "attach_only": False, "cols": 80, "rows": 24}
                async with srv._terminal_routes_lock:
                    srv._terminal_routes[tid2] = {
                        "user_id": "u_e2e",
                        "device_id": "d_e2e",
                        "owner": "u_e2e",
                        "raw_device_id": "d_e2e",
                        "shared_dispatch": False,
                        "established": False,
                        "cols": 80,
                        "rows": 24,
                        "clients": [c_new],
                        "pending": deque([c_new]),
                        "await_output": None,
                    }
                await send_to_core(
                    "u_e2e",
                    "d_e2e",
                    {
                        "type": "term_open",
                        "term_id": tid2,
                        "reopen_from": tid1,
                        "require_cwd": True,
                        "cols": 80,
                        "rows": 24,
                    },
                )
                await asyncio.sleep(0.2)
                ready_msgs = [m for m in _drain_queue(q_new) if m.get("type") == "term_ready"]
                assert len(ready_msgs) == 1 and ready_msgs[0]["cwd"] == str(dir_b)
                # No cross-talk to old terminal queues
                assert _drain_queue(q1) == [] and _drain_queue(q2) == []
            finally:
                if mgr2 is not None:
                    mgr2.shutdown()
                    if mgr2._cwd_store:
                        mgr2._cwd_store.close()
                async with srv._terminal_routes_lock:
                    srv._terminal_routes.clear()

    _run(scenario())


def _setup_isolated_ws_redis(monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config):
    backing = redis.Redis(
        unix_socket_path=pytestconfig._flops_test_redis_socket,  # type: ignore[attr-defined]
        db=8,
        decode_responses=True,
    )
    backing.flushdb()
    monkeypatch.setattr(srv, "redis_client_user", backing)
    monkeypatch.setattr(redis_clients, "redis_client_user", backing)
    srv.app.state.redis_user = backing
    return backing


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Real Linux PTY WebSocket E2E")
def test_real_web_cookie_ws_cd_crash_and_reactivate_e2e(monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config):
    """Real FastAPI /api/ws/terminal E2E using FlopsWeb production HttpOnly Cookie auth (NO access_token query)."""
    desktop_root = str(Path(__file__).resolve().parents[2] / "FlopsDesktop")
    if desktop_root not in sys.path:
        sys.path.insert(0, desktop_root)
    from python_core.executor.terminal import TerminalManager

    uid = f"u_cookie_{uuid.uuid4().hex[:8]}"
    tok = f"tok_cookie_{uuid.uuid4().hex[:12]}"
    did = "dev_cookie_01"

    with tempfile.TemporaryDirectory(prefix="flops_cookie_ws_e2e_") as td:
        root = Path(td).resolve()
        ws_root = root / "ws"
        dir_a = ws_root / "a"
        dir_b = ws_root / "b"
        ws_root.mkdir()
        dir_a.mkdir()
        dir_b.mkdir()
        db_path = root / "terminal_cwd.db"

        active_mgr: List[TerminalManager] = []
        server_loop_holder: List[asyncio.AbstractEventLoop] = []

        def dispatch_from_core(payload: Dict[str, Any]) -> None:
            if not server_loop_holder:
                return
            loop = server_loop_holder[0]
            mtype = payload.get("type")
            if mtype == "term_snapshot":
                asyncio.run_coroutine_threadsafe(
                    srv._terminal_reconcile_snapshot(uid, did, payload, conn_id="c-cookie"), loop
                )
            elif isinstance(mtype, str) and mtype.startswith("term_"):
                asyncio.run_coroutine_threadsafe(srv._terminal_forward_to_client(uid, did, payload), loop)

        async def send_to_core(_u: str, _d: str, payload: Dict[str, Any]) -> bool:
            if not server_loop_holder:
                server_loop_holder.append(asyncio.get_running_loop())
            if not active_mgr:
                return False
            active_mgr[0].handle_message(payload)
            return True

        monkeypatch.setattr(srv, "_terminal_send_to_executor", send_to_core)

        mgr1 = TerminalManager()
        mgr1.configure(default_cwd=str(ws_root), device_id=did, path_policy=lambda: (ws_root, False), state_db_path=db_path)
        active_mgr.append(mgr1)
        mgr1.bind_ws_sender(dispatch_from_core)

        tid1 = "cook11112222333344445555"
        tid2 = "cook99992222333344445555"
        mgr2 = None
        backing = None
        try:
            with TestClient(srv.app) as client:
                backing = _setup_isolated_ws_redis(monkeypatch, pytestconfig)
                backing.setex(f"access_token_lookup:{tok}", 3600, uid)
                backing.setex(f"access_token:{uid}:{tok}", 3600, "synthetic-cookie-test")
                backing.set(srv._executor_record_key(uid, did), json.dumps({"capabilities": ["executor.terminal"]}))
                cookie_headers = {"Cookie": f"estore_access_token={tok}"}
                # 1. Connect WITHOUT access_token query param (Web Cookie mode)
                with client.websocket_connect(
                    f"/api/ws/terminal?device_id={did}&term_id={tid1}&cwd={dir_a}&cols=80&rows=24",
                    headers=cookie_headers,
                ) as ws1:
                    ready = ws1.receive_json()
                    assert ready["type"] == "term_ready" and ready["cwd"] == str(dir_a)

                    # 2. cd to dir_b over live Cookie WS
                    ws1.send_json({"type": "term_input", "data_b64": base64.b64encode(f"cd {dir_b}\n".encode()).decode()})
                    deadline = time.time() + 2.5
                    while time.time() < deadline:
                        rec = mgr1._cwd_store.get(device_id=did, term_id=tid1, owner_scope="owner")
                        if rec and rec["last_cwd"] == str(dir_b):
                            break
                        time.sleep(0.05)
                    assert mgr1._cwd_store.get(device_id=did, term_id=tid1, owner_scope="owner")["last_cwd"] == str(dir_b), (
                        f"sess={mgr1._sessions.get(tid1)}, "
                        f"exe={os.readlink(f'/proc/{mgr1._sessions[tid1].pid}/exe') if tid1 in mgr1._sessions else None}, "
                        f"cwd={os.readlink(f'/proc/{mgr1._sessions[tid1].pid}/cwd') if tid1 in mgr1._sessions else None}, "
                        f"store={mgr1._cwd_store.get(device_id=did, term_id=tid1, owner_scope='owner')}"
                    )

                    # 3. Core crashes & restarts while Web WS stays open
                    mgr1.bind_ws_sender(None)
                    mgr1.shutdown()
                    active_mgr.clear()
                    time.sleep(0.15)
                    if mgr1._cwd_store:
                        mgr1._cwd_store.close()

                    mgr2 = TerminalManager()
                    mgr2.configure(
                        default_cwd=str(ws_root), device_id=did, path_policy=lambda: (ws_root, False), state_db_path=db_path
                    )
                    active_mgr.append(mgr2)
                    mgr2.bind_ws_sender(dispatch_from_core)

                    gone = None
                    for _ in range(30):
                        msg = ws1.receive_json()
                        if msg.get("type") == "term_error" and msg.get("code") == "session_gone":
                            gone = msg
                            break
                    assert gone is not None
                    assert gone["cwd_status"] == "valid"
                    assert gone["last_cwd"] == str(dir_b)

                # 4. Reactivate via Cookie WS with reopen_from=tid1
                with client.websocket_connect(
                    f"/api/ws/terminal?device_id={did}&term_id={tid2}&reopen_from={tid1}&require_cwd=1&cols=80&rows=24",
                    headers=cookie_headers,
                ) as ws2:
                    ready2 = ws2.receive_json()
                    assert ready2["type"] == "term_ready" and ready2["cwd"] == str(dir_b)
                if mgr2 is not None:
                    mgr2.bind_ws_sender(None)
        finally:
            if mgr2 is not None:
                mgr2.shutdown()
                if mgr2._cwd_store:
                    mgr2._cwd_store.close()
            else:
                mgr1.shutdown()
                if mgr1._cwd_store:
                    mgr1._cwd_store.close()
            if backing is not None:
                backing.flushdb()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Real Linux PTY Cross-Account Security E2E")
def test_cross_account_shared_executor_isolation_no_rce_no_oracle_e2e(
    monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
):
    """Cross-account E2E over real /api/ws/terminal verifying:
    - Grantee CANNOT attach/control/kill owner's detached terminal (gets access_denied + WS close)
    - Grantee CANNOT receive owner's term_exit / last_cwd
    - Grantee CANNOT delete owner's SQLite cwd row via reopen_from
    - Grantee CANNOT probe outside-workspace path existence (existing vs non-existing identical unauthorized)."""
    desktop_root = str(Path(__file__).resolve().parents[2] / "FlopsDesktop")
    if desktop_root not in sys.path:
        sys.path.insert(0, desktop_root)
    from python_core.executor.terminal import TerminalManager

    owner_uid = f"u_owner_{uuid.uuid4().hex[:8]}"
    grantee_uid = f"u_grantee_{uuid.uuid4().hex[:8]}"
    owner_tok = f"tok_owner_{uuid.uuid4().hex[:12]}"
    grantee_tok = f"tok_grantee_{uuid.uuid4().hex[:12]}"
    raw_did = "dev_shared_01"
    shared_did = srv._xshare.compose_shared_id(owner_uid, raw_did)

    orig_xref = srv._xref

    def fake_xref(uid: str, did: str):
        if uid == grantee_uid and did == shared_did:
            return srv._xshare.ExecRef(
                actor=grantee_uid, owner=owner_uid, device_id=raw_did, public_id=shared_did, shared=True
            )
        return orig_xref(uid, did)

    monkeypatch.setattr(srv, "_xref", fake_xref)
    orig_rec_key = srv._executor_record_key
    monkeypatch.setattr(
        srv,
        "_executor_record_key",
        lambda u, d: orig_rec_key(owner_uid, raw_did) if (u == grantee_uid and d == shared_did) else orig_rec_key(u, d),
    )

    with tempfile.TemporaryDirectory(prefix="flops_xacct_e2e_") as td:
        root = Path(td).resolve()
        ws_root = root / "ws"
        outside_exists = root / "outside_secret"
        outside_missing = root / "outside_nonexistent"
        ws_root.mkdir()
        outside_exists.mkdir()
        db_path = root / "terminal_cwd.db"

        server_loop_holder: List[asyncio.AbstractEventLoop] = []

        def dispatch_from_core(payload: Dict[str, Any]) -> None:
            if not server_loop_holder:
                return
            loop = server_loop_holder[0]
            if isinstance(payload.get("type"), str) and payload["type"].startswith("term_") and payload["type"] != "term_snapshot":
                asyncio.run_coroutine_threadsafe(srv._terminal_forward_to_client(owner_uid, raw_did, payload), loop)

        mgr = TerminalManager()
        # Owner has allow_outside=True so owner can open a shell outside workspace; grantee MUST remain confined
        mgr.configure(default_cwd=str(ws_root), device_id=raw_did, path_policy=lambda: (ws_root, True), state_db_path=db_path)
        mgr.bind_ws_sender(dispatch_from_core)

        async def send_to_core(_u: str, _d: str, payload: Dict[str, Any]) -> bool:
            if not server_loop_holder:
                server_loop_holder.append(asyncio.get_running_loop())
            mgr.handle_message(payload)
            return True

        monkeypatch.setattr(srv, "_terminal_send_to_executor", send_to_core)

        owner_tid = "ownr11112222333344445555"
        backing = None
        try:
            with TestClient(srv.app) as client:
                backing = _setup_isolated_ws_redis(monkeypatch, pytestconfig)
                backing.setex(f"access_token_lookup:{owner_tok}", 3600, owner_uid)
                backing.setex(f"access_token:{owner_uid}:{owner_tok}", 3600, "synthetic-owner-test")
                backing.setex(f"access_token_lookup:{grantee_tok}", 3600, grantee_uid)
                backing.setex(f"access_token:{grantee_uid}:{grantee_tok}", 3600, "synthetic-grantee-test")
                backing.set(srv._executor_record_key(owner_uid, raw_did), json.dumps({"capabilities": ["executor.terminal"]}))
                # 1. Owner opens a terminal in outside_exists and then detaches (closes WS without kill)
                with client.websocket_connect(
                    f"/api/ws/terminal?access_token={owner_tok}&device_id={raw_did}&term_id={owner_tid}&cwd={outside_exists}"
                ) as ws_owner:
                    r = ws_owner.receive_json()
                    assert r["type"] == "term_ready" and r["cwd"] == str(outside_exists)
                assert owner_tid in mgr._sessions

                # 2. Grantee tries to hijack owner's detached terminal via shared_did
                with client.websocket_connect(
                    f"/api/ws/terminal?access_token={grantee_tok}&device_id={shared_did}&term_id={owner_tid}"
                ) as ws_attacker:
                    err = ws_attacker.receive_json()
                    assert err["type"] == "term_error" and err["code"] == "access_denied"
                    # Attempt to send RCE input after access_denied -> server closes WS!
                    with pytest.raises((WebSocketDisconnect, RuntimeError)):
                        ws_attacker.send_json(
                            {"type": "term_input", "data_b64": base64.b64encode(b"touch pwned\n").decode()}
                        )
                        ws_attacker.receive_json()
                assert not (outside_exists / "pwned").exists()
                assert owner_tid in mgr._sessions

                # 3. Grantee tries to probe outside_exists vs outside_missing -> identical unauthorized
                probe_results = []
                for idx, path_cand in enumerate((outside_exists, outside_missing)):
                    probe_tid = f"prb{idx}11112222333344445555"
                    with client.websocket_connect(
                        f"/api/ws/terminal?access_token={grantee_tok}&device_id={shared_did}&term_id={probe_tid}&cwd={path_cand}&require_cwd=1"
                    ) as ws_probe:
                        res = ws_probe.receive_json()
                        probe_results.append((res.get("code"), res.get("cwd_status"), res.get("last_cwd")))
                assert probe_results == [
                    ("cwd_required", "unauthorized", ""),
                    ("cwd_required", "unauthorized", ""),
                ]

                # 4. Grantee cannot read or delete owner's SQLite row via reopen_from
                reopen_tid = "grnt11112222333344445555"
                with client.websocket_connect(
                    f"/api/ws/terminal?access_token={grantee_tok}&device_id={shared_did}&term_id={reopen_tid}&reopen_from={owner_tid}&require_cwd=1"
                ) as ws_ro:
                    ro_err = ws_ro.receive_json()
                    assert ro_err["code"] == "cwd_required" and ro_err["cwd_status"] == "missing"
                # Owner's SQLite row is completely untouched
                assert mgr._cwd_store.get(device_id=raw_did, term_id=owner_tid, owner_scope="owner")["last_cwd"] == str(
                    outside_exists
                )
                mgr.bind_ws_sender(None)
        finally:
            mgr.shutdown()
            if mgr._cwd_store:
                mgr._cwd_store.close()
            if backing is not None:
                backing.flushdb()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Real Linux PTY Dead-Tab Kill E2E")
def test_dead_tab_same_scope_term_kill_cleans_db_while_cross_account_blocked_e2e(
    monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
):
    """Verify closing a dead tab after Core restart cleans same-scope persisted cwd via term_kill,
    while cross-account grantee STILL cannot delete owner's persisted cwd or inject term_input."""
    desktop_root = str(Path(__file__).resolve().parents[2] / "FlopsDesktop")
    if desktop_root not in sys.path:
        sys.path.insert(0, desktop_root)
    from python_core.executor.terminal import TerminalManager

    owner_uid = f"u_dead_own_{uuid.uuid4().hex[:8]}"
    grantee_uid = f"u_dead_grn_{uuid.uuid4().hex[:8]}"
    owner_tok = f"tok_dead_own_{uuid.uuid4().hex[:12]}"
    grantee_tok = f"tok_dead_grn_{uuid.uuid4().hex[:12]}"
    raw_did = "dev_dead_kill_01"
    shared_did = srv._xshare.compose_shared_id(owner_uid, raw_did)

    orig_xref = srv._xref

    def fake_xref(uid: str, did: str):
        if uid == grantee_uid and did == shared_did:
            return srv._xshare.ExecRef(
                actor=grantee_uid, owner=owner_uid, device_id=raw_did, public_id=shared_did, shared=True
            )
        return orig_xref(uid, did)

    monkeypatch.setattr(srv, "_xref", fake_xref)
    orig_rec_key = srv._executor_record_key
    monkeypatch.setattr(
        srv,
        "_executor_record_key",
        lambda u, d: orig_rec_key(owner_uid, raw_did) if (u == grantee_uid and d == shared_did) else orig_rec_key(u, d),
    )

    with tempfile.TemporaryDirectory(prefix="flops_dead_kill_e2e_") as td:
        root = Path(td).resolve()
        ws_root = root / "ws"
        dir_b = ws_root / "dir_b"
        ws_root.mkdir()
        dir_b.mkdir()
        db_path = root / "terminal_cwd.db"

        server_loop_holder: List[asyncio.AbstractEventLoop] = []

        def dispatch_from_core(payload: Dict[str, Any]) -> None:
            if not server_loop_holder:
                return
            loop = server_loop_holder[0]
            if isinstance(payload.get("type"), str) and payload["type"].startswith("term_") and payload["type"] != "term_snapshot":
                asyncio.run_coroutine_threadsafe(srv._terminal_forward_to_client(owner_uid, raw_did, payload), loop)

        # Simulate Core already restarted: no live session, only owner's persisted cwd row in SQLite
        mgr = TerminalManager()
        mgr.configure(default_cwd=str(ws_root), device_id=raw_did, path_policy=lambda: (ws_root, False), state_db_path=db_path)
        mgr.bind_ws_sender(dispatch_from_core)
        dead_tid = "dead11112222333344445555"
        mgr._cwd_store.upsert(
            device_id=raw_did,
            term_id=dead_tid,
            owner_scope="owner",
            initial_cwd=str(ws_root),
            last_cwd=str(dir_b),
            cwd_source="proc",
            cwd_reliable=True,
        )

        forwarded_types: List[str] = []

        async def send_to_core(_u: str, _d: str, payload: Dict[str, Any]) -> bool:
            if not server_loop_holder:
                server_loop_holder.append(asyncio.get_running_loop())
            forwarded_types.append(f"{payload.get('type')}:{payload.get('actor_user_id')}:{payload.get('shared_dispatch')}")
            mgr.handle_message(payload)
            return True

        monkeypatch.setattr(srv, "_terminal_send_to_executor", send_to_core)

        backing = None
        try:
            with TestClient(srv.app) as client:
                backing = _setup_isolated_ws_redis(monkeypatch, pytestconfig)
                backing.setex(f"access_token_lookup:{owner_tok}", 3600, owner_uid)
                backing.setex(f"access_token:{owner_uid}:{owner_tok}", 3600, "synthetic-owner")
                backing.setex(f"access_token_lookup:{grantee_tok}", 3600, grantee_uid)
                backing.setex(f"access_token:{grantee_uid}:{grantee_tok}", 3600, "synthetic-grantee")
                backing.set(srv._executor_record_key(owner_uid, raw_did), json.dumps({"capabilities": ["executor.terminal"]}))

                # 1) Grantee connects to dead_tid via shared_did (attach_only=1), gets session_gone(missing)
                #    and sends term_kill -> MUST NOT delete owner's SQLite row!
                with client.websocket_connect(
                    f"/api/ws/terminal?access_token={grantee_tok}&device_id={shared_did}&term_id={dead_tid}&attach_only=1"
                ) as ws_g:
                    gone_g = ws_g.receive_json()
                    assert gone_g["code"] == "session_gone" and gone_g["cwd_status"] == "missing"
                    ws_g.send_json({"type": "term_kill"})
                    time.sleep(0.15)
                assert mgr._cwd_store.get(device_id=raw_did, term_id=dead_tid, owner_scope="owner")["last_cwd"] == str(dir_b)

                # 2) Owner connects to dead_tid (attach_only=1), gets session_gone(valid, dir_b).
                #    term_input MUST still be dropped (not authorized), while term_kill MUST forward and clean DB!
                forwarded_types.clear()
                with client.websocket_connect(
                    f"/api/ws/terminal?access_token={owner_tok}&device_id={raw_did}&term_id={dead_tid}&attach_only=1"
                ) as ws_o:
                    gone_o = ws_o.receive_json()
                    assert gone_o["code"] == "session_gone" and gone_o["cwd_status"] == "valid" and gone_o["last_cwd"] == str(dir_b)
                    ws_o.send_json({"type": "term_input", "data_b64": base64.b64encode(b"id\n").decode()})
                    ws_o.send_json({"type": "term_kill"})
                    deadline = time.time() + 2.0
                    while time.time() < deadline:
                        if mgr._cwd_store.get(device_id=raw_did, term_id=dead_tid, owner_scope="owner") is None:
                            break
                        time.sleep(0.05)
                assert mgr._cwd_store.get(device_id=raw_did, term_id=dead_tid, owner_scope="owner") is None
                assert not any(x.startswith("term_input:") for x in forwarded_types)
                assert any(x == f"term_kill:{owner_uid}:False" for x in forwarded_types)
                mgr.bind_ws_sender(None)
        finally:
            mgr.shutdown()
            if mgr._cwd_store:
                mgr._cwd_store.close()
            if backing is not None:
                backing.flushdb()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Real Linux PTY Dual-Client Concurrent Reactivate E2E")
def test_dual_client_concurrent_reactivation_over_real_ws_spawns_single_shell_e2e(
    monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
):
    """Two real WS clients reactivating the SAME dead tab simultaneously over /api/ws/terminal:
    - Winner gets term_ready and spawns the ONLY shell process on Core (zero orphan).
    - Loser gets term_error(code='already_reactivated', active_term_id=winner_tid).
    - Loser then converges by attaching (attach_only=1) to winner_tid and receives term_ready(replay=True)."""
    desktop_root = str(Path(__file__).resolve().parents[2] / "FlopsDesktop")
    if desktop_root not in sys.path:
        sys.path.insert(0, desktop_root)
    from python_core.executor.terminal import TerminalManager

    uid = f"u_dual_{uuid.uuid4().hex[:8]}"
    tok = f"tok_dual_{uuid.uuid4().hex[:12]}"
    did = "dev_dual_01"
    dead_tid = "dead_dual_111122223333"
    tid_a = "dualA_1111222233334444"
    tid_b = "dualB_1111222233334444"

    with tempfile.TemporaryDirectory(prefix="flops_dual_reactivate_") as td:
        root = Path(td).resolve()
        ws_root = root / "ws"
        dir_b = ws_root / "dir_b"
        ws_root.mkdir()
        dir_b.mkdir()
        db_path = root / "terminal_cwd.db"

        server_loop_holder: List[asyncio.AbstractEventLoop] = []

        def dispatch_from_core(payload: Dict[str, Any]) -> None:
            if not server_loop_holder:
                return
            loop = server_loop_holder[0]
            if isinstance(payload.get("type"), str) and payload["type"].startswith("term_") and payload["type"] != "term_snapshot":
                asyncio.run_coroutine_threadsafe(srv._terminal_forward_to_client(uid, did, payload), loop)

        mgr = TerminalManager()
        mgr.configure(default_cwd=str(ws_root), device_id=did, path_policy=lambda: (ws_root, False), state_db_path=db_path)
        mgr.bind_ws_sender(dispatch_from_core)
        mgr._cwd_store.upsert(
            device_id=did,
            term_id=dead_tid,
            owner_scope="owner",
            initial_cwd=str(ws_root),
            last_cwd=str(dir_b),
            cwd_source="proc",
            cwd_reliable=True,
        )

        async def send_to_core(_u: str, _d: str, payload: Dict[str, Any]) -> bool:
            if not server_loop_holder:
                server_loop_holder.append(asyncio.get_running_loop())
            mgr.handle_message(payload)
            return True

        monkeypatch.setattr(srv, "_terminal_send_to_executor", send_to_core)

        backing = None
        try:
            with TestClient(srv.app) as client:
                backing = _setup_isolated_ws_redis(monkeypatch, pytestconfig)
                backing.setex(f"access_token_lookup:{tok}", 3600, uid)
                backing.setex(f"access_token:{uid}:{tok}", 3600, "synthetic-dual")
                backing.set(srv._executor_record_key(uid, did), json.dumps({"capabilities": ["executor.terminal"]}))

                with client.websocket_connect(
                    f"/api/ws/terminal?access_token={tok}&device_id={did}&term_id={tid_a}&reopen_from={dead_tid}&require_cwd=1"
                ) as ws_a:
                    r_a = ws_a.receive_json()
                    assert r_a["type"] == "term_ready" and r_a["cwd"] == str(dir_b)

                    # Second client clicks reactivate on the SAME dead_tid -> rejected with already_reactivated
                    with client.websocket_connect(
                        f"/api/ws/terminal?access_token={tok}&device_id={did}&term_id={tid_b}&reopen_from={dead_tid}&require_cwd=1"
                    ) as ws_b:
                        r_b = ws_b.receive_json()
                        assert r_b["type"] == "term_error"
                        assert r_b["code"] == "already_reactivated"
                        assert r_b["active_term_id"] == tid_a

                    # Only ONE live shell exists on Core (zero orphan shell!)
                    assert list(mgr._sessions.keys()) == [tid_a]

                    # Losing client converges seamlessly by attaching to winner tid_a with attach_only=1
                    with client.websocket_connect(
                        f"/api/ws/terminal?access_token={tok}&device_id={did}&term_id={tid_a}&attach_only=1"
                    ) as ws_b_attach:
                        r_attach = ws_b_attach.receive_json()
                        assert r_attach["type"] == "term_ready" and r_attach["replay"] is True
                mgr.bind_ws_sender(None)
        finally:
            mgr.shutdown()
            if mgr._cwd_store:
                mgr._cwd_store.close()
            if backing is not None:
                backing.flushdb()


def test_corrupt_db_preserved_and_executor_boots_cleanly_e2e():
    desktop_root = str(Path(__file__).resolve().parents[2] / "FlopsDesktop")
    if desktop_root not in sys.path:
        sys.path.insert(0, desktop_root)
    from python_core.executor.terminal import TerminalManager

    with tempfile.TemporaryDirectory(prefix="flops_corrupt_boot_") as td:
        root = Path(td).resolve()
        ws = root / "ws"
        ws.mkdir()
        db_path = root / "terminal_cwd.db"
        corrupt_payload = b"CORRUPT-SQLITE-HEADER-DO-NOT-DELETE"
        db_path.write_bytes(corrupt_payload)

        mgr = TerminalManager()
        sent: List[Dict[str, Any]] = []
        # MUST NOT raise or block executor startup!
        mgr.configure(default_cwd=str(ws), device_id="d_corrupt", path_policy=lambda: (ws, False), state_db_path=db_path)
        mgr.bind_ws_sender(sent.append)
        try:
            backups = list(root.glob("terminal_cwd.db.corrupt.*"))
            assert len(backups) == 1
            assert backups[0].read_bytes() == corrupt_payload
            assert sent[0] == {"type": "term_snapshot", "live_term_ids": []}
        finally:
            mgr.shutdown()
            if mgr._cwd_store:
                mgr._cwd_store.close()

"""执行端共享：授权 / 访问解析 / 下发 / 事件路由 / 对话密钥暂存 / 撤权。

主线是**越权做不到**：未授权的组合 id 什么都拿不到、共享设备不能转授、浏览器不共享、
执行端（机器主人）不能往被授权方对话里塞未经核对的钥匙。其次才是功能：被授权方能像自己的
设备一样派发，回传事件回到发起账号并能唤醒它的加密对话。

跨组件联调一节把**真实的执行端任务表**（FlopsDesktop/python_core/executor/bg_task_registry.py）
接在服务端 ws_executor 上：服务端下发 → 执行端按新 Core 逻辑暂存密钥 → 完成事件 → 服务端核对、路由、唤醒；
老 Core（不认 k_conv_escrow）与重连重发两条路径同样走一遍。
"""
import asyncio
import base64
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_BACKEND)
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ROOT)

import server  # noqa: E402
from fastapi import HTTPException, WebSocketDisconnect  # noqa: E402
from redis import Redis  # noqa: E402

from agent.conversation_system.store import (  # noqa: E402
    get_running_bg_tasks_for_device,
    pending_task_events_key,
    running_bg_tasks_key,
)
from agent.tools import executor_routing  # noqa: E402
from agent.tools import executor_sharing as xs  # noqa: E402
from agent.tools.executor_directory import device_key, devices_set_key  # noqa: E402
from infra import redis_clients  # noqa: E402

r = Redis(db=7, decode_responses=True)
redis_clients.redis_client_user = r
server.redis_client_user = r
executor_routing.redis_client_user = r

ESCROW_CAP = xs.CONV_KEY_ESCROW_CAPABILITY
KCONV = os.urandom(32)


def _ids():
    s = uuid.uuid4().hex[:8]
    return f"owner_{s}", f"guest_{s}", f"dev_{s}"


def _register(owner: str, did: str, *, caps: Optional[List[str]] = None, online: bool = True) -> None:
    caps = caps if caps is not None else ["executor.command.exec", "executor.files.read", "executor.browser", ESCROW_CAP]
    rec = {
        "user_id": owner, "device_id": did, "device_name": f"Linux-{did}", "capabilities": caps,
        "status": "online" if online else "offline", "ws_connected": online,
        "updated_at": "2026-11-22T00:00:00+00:00",
    }
    r.set(device_key(owner, did), json.dumps(rec))
    r.sadd(devices_set_key(owner), did)


def _user(uid: str) -> None:
    r.set(f"user:{uid}", json.dumps({"id": uid}))


class _Patched:
    def __init__(self, **attrs: Any):
        self.attrs = attrs
        self.orig: Dict[str, Any] = {}

    def __enter__(self):
        for k, v in self.attrs.items():
            self.orig[k] = getattr(server, k)
            setattr(server, k, v)
        return self

    def __exit__(self, *a: Any):
        for k, v in self.orig.items():
            setattr(server, k, v)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── 授权存储 ────────────────────────────────────────────────────────────────


def test_grant_revoke_roundtrip_and_reverse_index_heals():
    owner, guest, did = _ids()
    assert not xs.is_granted(r, owner, did, guest)
    xs.grant(r, owner, did, guest)
    assert xs.is_granted(r, owner, did, guest)
    assert xs.list_shared_refs(r, guest) == [(owner, did)]
    assert [g["user_id"] for g in xs.list_grantees(r, owner, did)] == [guest]
    assert xs.revoke(r, owner, did, guest) is True
    assert not xs.is_granted(r, owner, did, guest)
    assert xs.list_shared_refs(r, guest) == []
    # 反查索引残留（例如撤权时 SREM 失败）读时自愈
    r.sadd(xs.shared_with_key(guest), json.dumps([owner, did], separators=(",", ":")))
    assert xs.list_shared_refs(r, guest) == []
    assert r.scard(xs.shared_with_key(guest)) == 0


def test_cannot_share_with_self():
    owner, _, did = _ids()
    with pytest.raises(ValueError):
        xs.grant(r, owner, did, owner)
    assert not xs.is_granted(r, owner, did, owner)


# ── 访问解析 ────────────────────────────────────────────────────────────────


def test_resolve_ref_only_honours_valid_grant():
    owner, guest, did = _ids()
    _register(owner, did)
    pub = xs.compose_shared_id(owner, did)
    # 未授权：组合 id 留在调用方自己的命名空间 → 查不到
    ref = xs.resolve_ref(r, guest, pub)
    assert not ref.shared and xs.load_record(r, guest, pub) is None
    # 拿原始 did 冒充：也只查自己名下
    assert xs.load_record(r, guest, did) is None
    xs.grant(r, owner, did, guest)
    ref = xs.resolve_ref(r, guest, pub)
    assert ref.shared and (ref.owner, ref.device_id, ref.actor) == (owner, did, guest)
    rec = xs.load_record(r, guest, pub)
    assert rec is not None and rec["shared"] is True and rec["device_id"] == pub
    assert rec["owner_user_id"] == owner and rec["raw_device_id"] == did
    assert "executor.browser" not in rec["capabilities"] and ESCROW_CAP in rec["capabilities"]
    # 第三人拿同一个组合 id：没授权就没有
    assert xs.load_record(r, "stranger_" + did, pub) is None
    xs.revoke(r, owner, did, guest)
    assert xs.load_record(r, guest, pub) is None


def test_lists_include_shared_with_marker_and_owner_sees_grantees():
    owner, guest, did = _ids()
    _register(owner, did)
    own_did = "own_" + did
    _register(guest, own_did)
    xs.grant(r, owner, did, guest)
    pub = xs.compose_shared_id(owner, did)
    guest_view = server._list_accessible_devices_sync(guest)
    by_id = {d["device_id"]: d for d in guest_view}
    assert by_id[own_did]["shared"] is False
    assert by_id[pub]["shared"] is True and by_id[pub]["owner_user_id"] == owner
    owner_view = {d["device_id"]: d for d in server._list_accessible_devices_sync(owner)}
    assert [g["user_id"] for g in owner_view[did]["shared_with"]] == [guest]
    # 路由层（模型可见列表 / 解析）同样看得到共享设备
    online_ids = [e["device_id"] for e in executor_routing._list_online_local_executors(guest)]
    assert pub in online_ids and own_did in online_ids
    assert executor_routing._resolve_executor_id(guest, pub)["device_id"] == pub
    # 离线但有记录的设备也能被授权、出现在被授权方列表（离线态）
    off = "off_" + did
    _register(owner, off, online=False)
    xs.grant(r, owner, off, guest)
    regs = {e["device_id"]: e for e in executor_routing._list_registered_local_executors(guest)}
    assert regs[xs.compose_shared_id(owner, off)]["online"] is False


# ── 授权管理端点：只认自己的设备，不能转授 ──────────────────────────────────


def test_share_endpoints_owner_only_and_no_reshare():
    owner, guest, did = _ids()
    third = "third_" + did
    for u in (owner, guest, third):
        _user(u)
    _register(owner, did, online=False)  # 离线但有记录也能授权
    out = _run(server.grant_local_executor_share(did, {"user_id": guest}, user_id=owner))
    assert out["ok"] and out["grantee"]["user_id"] == guest and "密钥" in out["notice"]
    pub = xs.compose_shared_id(owner, did)
    # 被授权方转授：组合 id → 403；冒用原始 did → 不是他的 → 404
    with pytest.raises(HTTPException) as e1:
        _run(server.grant_local_executor_share(pub, {"user_id": third}, user_id=guest))
    assert e1.value.status_code == 403
    with pytest.raises(HTTPException) as e2:
        _run(server.grant_local_executor_share(did, {"user_id": third}, user_id=guest))
    assert e2.value.status_code == 404
    assert not xs.is_granted(r, owner, did, third)
    # 被授权方也不能撤别人的授权 / 查看授权列表
    with pytest.raises(HTTPException):
        _run(server.revoke_local_executor_share(pub, third, user_id=guest))
    with pytest.raises(HTTPException):
        _run(server.list_local_executor_shares(pub, user_id=guest))
    # 不存在的账号 / 自己
    with pytest.raises(HTTPException) as e3:
        _run(server.grant_local_executor_share(did, {"user_id": "nobody_" + did}, user_id=owner))
    assert e3.value.status_code == 404
    with pytest.raises(HTTPException):
        _run(server.grant_local_executor_share(did, {"user_id": owner}, user_id=owner))
    # 改名仍是主账号专属
    with pytest.raises(HTTPException) as e4:
        _run(server.rename_local_executor(pub, {"device_name": "x"}, user_id=guest))
    assert e4.value.status_code == 404
    listed = _run(server.list_local_executor_shares(did, user_id=owner))
    assert [g["user_id"] for g in listed["grantees"]] == [guest]


def test_grant_limits_are_per_owner_and_do_not_block_revocation(monkeypatch):
    owner, guest, did = _ids()
    _register(owner, did, online=False)
    _user(guest)
    monkeypatch.setattr(xs, "SHARE_WRITE_LIMIT", (2, 60))
    monkeypatch.setattr(xs, "SHARE_LOOKUP_MISS_LIMIT", (1, 600))
    monkeypatch.setattr(xs, "_rl_key", lambda bucket, uid, window: f"test_share_limit:{bucket}:{uid}")
    assert _run(server.grant_local_executor_share(did, {"user_id": guest}, user_id=owner))["ok"]
    with pytest.raises(HTTPException) as missing:
        _run(server.grant_local_executor_share(did, {"user_id": "missing_" + did}, user_id=owner))
    assert missing.value.status_code == 404
    with pytest.raises(HTTPException) as write_limit:
        _run(server.grant_local_executor_share(did, {"user_id": guest}, user_id=owner))
    assert write_limit.value.status_code == 429
    monkeypatch.setattr(xs, "SHARE_WRITE_LIMIT", (20, 60))
    with pytest.raises(HTTPException) as miss_limit:
        _run(server.grant_local_executor_share(did, {"user_id": guest}, user_id=owner))
    assert miss_limit.value.status_code == 429
    assert _run(server.revoke_local_executor_share(did, guest, user_id=owner))["revoked"]


# ── 下发：翻译、浏览器拒绝、密钥暂存与任务账 ───────────────────────────────


class _OwnerWS:
    """主账号执行端连接：收到 run_tool 就回一个 result，记录下发内容。"""

    def __init__(self, result: Optional[Dict[str, Any]] = None):
        self.sent: List[Dict[str, Any]] = []
        self.result = result or {"ok": True}
        self.closed = False

    async def send_json(self, payload: Dict[str, Any]) -> None:
        self.sent.append(payload)
        if payload.get("type") == "run_tool":
            tid = payload["task_id"]

            async def _reply():
                await asyncio.sleep(0)
                server._executor_link.receive({"type": "result", "task_id": tid, "result": self.result})

            asyncio.get_event_loop().create_task(_reply())

    async def close(self) -> None:
        self.closed = True


def _with_ws(owner: str, did: str, ws: Any):
    server._executor_ws_connections[(owner, did)] = ws


def test_dispatch_to_shared_device_translates_and_records():
    owner, guest, did = _ids()
    _register(owner, did)
    xs.grant(r, owner, did, guest)
    pub = xs.compose_shared_id(owner, did)
    ws = _OwnerWS()
    _with_ws(owner, did, ws)
    try:
        tid = uuid.uuid4().hex
        res = _run(server._send_run_tool_and_wait_stream(
            user_id=guest, device_id=pub, task_id=tid, tool_name="local_exec_command",
            arguments={"command": "sleep 1", "background": True, "device_id": pub},
            stream_sink=None, timeout_seconds=5, conversation_id="conv_" + tid,
            k_conv_blob="GUEST-KUSER-BLOB", k_agent_blob="GUEST-KAGENT-BLOB", k_conv_escrow=KCONV,
        ))
        assert res.get("ok") is True
        sent = ws.sent[0]
        assert sent["arguments"]["device_id"] == did  # 组合 id 不外泄给执行端
        assert "k_conv_blob" not in sent and "k_agent_blob" not in sent  # 不下发发起方 K_user 包裹 blob
        assert base64.b64decode(sent["k_conv_escrow"]) == KCONV
        rec = xs.load_task_actor(r, owner, did, tid)
        assert rec and rec["actor"] == guest and rec["conversation_id"] == "conv_" + tid
        assert "kconv" not in json.dumps({k: v for k, v in rec.items() if k not in ("kconv_nonce", "kconv_digest")})
        assert KCONV.hex() not in json.dumps(rec) and xs.verify_kconv(rec, KCONV)
        assert r.hget(xs.shared_convs_key(owner, did), "conv_" + tid) == guest
    finally:
        server._executor_ws_connections.pop((owner, did), None)


def test_dispatch_own_device_unchanged_and_never_sends_escrow():
    owner, _, did = _ids()
    _register(owner, did)
    ws = _OwnerWS()
    _with_ws(owner, did, ws)
    try:
        _run(server._send_run_tool_and_wait_stream(
            user_id=owner, device_id=did, task_id=uuid.uuid4().hex, tool_name="local_exec_command",
            arguments={"command": "x", "background": True}, stream_sink=None, timeout_seconds=5,
            conversation_id="c", k_conv_blob="OWN-BLOB", k_conv_escrow=KCONV,
        ))
        assert ws.sent[0]["k_conv_blob"] == "OWN-BLOB" and "k_conv_escrow" not in ws.sent[0]
    finally:
        server._executor_ws_connections.pop((owner, did), None)


def test_running_agent_attribution_comes_from_the_dispatch_actor():
    owner, guest, did = _ids()
    _register(owner, did)
    xs.grant(r, owner, did, guest)
    ws = _OwnerWS()
    _with_ws(owner, did, ws)
    try:
        for actor, target, expected in [(owner, did, True), (guest, xs.compose_shared_id(owner, did), False)]:
            _run(server._send_run_tool_and_wait_stream(
                user_id=actor, device_id=target, task_id=uuid.uuid4().hex, tool_name="local_codex_agent",
                arguments={"owner_dispatched": not expected}, stream_sink=None, timeout_seconds=5,
                conversation_id="fixture-conversation",
            ))
            assert ws.sent[-1]["owner_dispatched"] is expected
    finally:
        server._executor_ws_connections.pop((owner, did), None)


def test_dispatch_rejects_browser_and_unauthorised():
    owner, guest, did = _ids()
    _register(owner, did)
    pub = xs.compose_shared_id(owner, did)
    ws = _OwnerWS()
    _with_ws(owner, did, ws)
    try:
        res = _run(server._send_run_tool_and_wait_stream(
            user_id=guest, device_id=pub, task_id="t1", tool_name="local_exec_command",
            arguments={}, stream_sink=None, timeout_seconds=1, conversation_id="c",
        ))
        assert res["success"] is False and res["error_code"] == "executor_not_registered"
        xs.grant(r, owner, did, guest)
        res = _run(server._send_run_tool_and_wait_stream(
            user_id=guest, device_id=pub, task_id="t2", tool_name="local_browser_relay",
            arguments={}, stream_sink=None, timeout_seconds=1, conversation_id="c",
        ))
        assert res["error_code"] == "shared_executor_browser_disabled"
        assert ws.sent == []
        # HTTP 入口：浏览器 403，文件类放行
        with pytest.raises(HTTPException) as e:
            server._cocoder_require_online_executor(guest, pub, "local_browser_relay")
        assert e.value.status_code == 403
        assert server._cocoder_require_online_executor(guest, pub, "local_read_file") == pub
        xs.revoke(r, owner, did, guest)
        with pytest.raises(HTTPException):
            server._cocoder_require_online_executor(guest, pub, "local_read_file")
    finally:
        server._executor_ws_connections.pop((owner, did), None)


def test_shared_escrow_only_for_new_core_and_active_key():
    from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
    tok = set_active_kconv(KCONV)
    try:
        assert server._shared_conv_key_escrow("c1", [ESCROW_CAP]) == KCONV
        assert server._shared_conv_key_escrow("c1", ["executor.command.exec"]) is None  # 老 Core
    finally:
        clear_active_kconv(tok)
    assert server._shared_conv_key_escrow("c1", [ESCROW_CAP]) is None  # 本 run 无钥匙（非加密对话）


# ── 事件路由 ────────────────────────────────────────────────────────────────


def test_route_event_requires_task_and_conversation_and_survives_revoke():
    owner, guest, did = _ids()
    xs.grant(r, owner, did, guest)
    ref = xs.resolve_ref(r, guest, xs.compose_shared_id(owner, did))
    xs.record_shared_dispatch(r, ref, "task_a", "conv_g", kconv_check=xs.new_kconv_check(KCONV))
    rt = xs.route_event(r, owner, did, "task_a", "conv_g")
    assert (rt.user_id, rt.shared, rt.granted) == (guest, True, True) and rt.task_record
    # 执行端自起 id 的事件按「这台设备上被授权方用过的对话」兜底
    rt2 = xs.route_event(r, owner, did, "unknown_task", "conv_g")
    assert rt2.user_id == owner and rt2.task_record is None
    assert xs.route_event(r, owner, did, "task_a", "").user_id == owner
    assert xs.actor_conversation_ids(r, owner, did, guest) == ["conv_g"]
    # 主人自己的对话照旧归主人
    assert xs.route_event(r, owner, did, "own_task", "conv_owner").user_id == owner
    # 任务账里的对话与事件对不上 → 不信事件，归主人
    assert xs.route_event(r, owner, did, "task_a", "conv_other").user_id == owner
    xs.revoke(r, owner, did, guest)
    xs.forget_actor_conversations(r, owner, did, guest)
    rt3 = xs.route_event(r, owner, did, "task_a", "conv_g")
    assert rt3.user_id == guest and rt3.granted is False  # 已启动任务的完成仍回发起方
    xs.grant(r, owner, did, guest)
    assert xs.route_event(r, owner, did, "task_a", "conv_g").granted is False
    assert xs.route_event(r, owner, did, "unknown_task", "conv_g").user_id == owner  # 撤权后不再按对话兜底


def test_sync_tool_calls_do_not_write_task_ledger():
    owner, guest, did = _ids()
    xs.grant(r, owner, did, guest)
    ref = xs.resolve_ref(r, guest, xs.compose_shared_id(owner, did))
    xs.record_shared_dispatch(r, ref, "read_1", "conv_x", task_level=False)
    assert xs.load_task_actor(r, owner, did, "read_1") is None
    assert r.hget(xs.shared_convs_key(owner, did), "conv_x") == guest
    assert xs.dispatch_may_emit_events("local_exec_command", {"background": True})
    assert not xs.dispatch_may_emit_events("local_read_file", {})
    assert xs.dispatch_may_emit_events("subagent_start", {})


# ── ws_executor：回传事件归属 + 密钥核对 + 唤醒（含跨组件联调） ───────────────


class _ExecutorWS:
    """模拟执行端 WebSocket：先 auth，再按序吐出事件，然后断开。"""

    def __init__(self, token: str, device_id: str, events: List[Dict[str, Any]]):
        self.incoming = [{"type": "auth", "access_token": token, "device_id": device_id,
                          "device_name": "Linux-test", "core_version": "99.0.0",
                          "capabilities": ["executor.command.exec", ESCROW_CAP]}] + list(events)
        self.sent: List[Dict[str, Any]] = []
        self.client = ("127.0.0.1", 1)
        self.app = SimpleNamespace(state=SimpleNamespace(redis_user=r))

    async def accept(self) -> None:
        return None

    async def receive_text(self) -> str:
        await asyncio.sleep(0)
        if self.incoming:
            return json.dumps(self.incoming.pop(0))
        for _ in range(20):
            await asyncio.sleep(0.01)
        raise WebSocketDisconnect()

    async def send_json(self, payload: Dict[str, Any]) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        return None


def _drive_executor(owner: str, did: str, events: List[Dict[str, Any]], transport_key: Any = None):
    spawned: List[tuple] = []
    notified: List[tuple] = []

    async def fake_spawn(uid, cid, kcw=None, kaw=None, **kw):
        spawned.append((uid, cid, kcw, kaw))

    async def fake_notify(uid, **kw):
        notified.append((uid, kw.get("conversation_id"), kw.get("device_id"), kw.get("status")))

    ws = _ExecutorWS("tok-" + owner, did, events)
    patches: Dict[str, Any] = dict(
        get_user_id_from_token=lambda tok, _r: tok[len("tok-"):] if tok.startswith("tok-") else None,
        _maybe_spawn_background_run_for_task=fake_spawn,
        _inbox_sse_notify_task_status=fake_notify,
    )
    if transport_key is not None:
        patches["TRANSPORT_KEY"] = transport_key
    with _Patched(**patches):
        _run(server.ws_executor(ws))
    return ws, spawned, notified


def _test_transport_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from flops_agent.crypto import transport_key_from_pem
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())
    return transport_key_from_pem(pem)


def _wire(tk: Any, k: bytes) -> str:
    from flops_agent.crypto import encrypt_with_transport_pub
    return base64.b64encode(encrypt_with_transport_pub(tk, k)).decode()


def _pending(uid: str, cid: str) -> List[Dict[str, Any]]:
    return [json.loads(x) for x in r.lrange(pending_task_events_key(uid, cid), 0, -1)]


def _shared_task(owner: str, guest: str, did: str, kconv: Optional[bytes]) -> tuple:
    tid = "bg_" + uuid.uuid4().hex[:10]
    cid = "gconv_" + uuid.uuid4().hex[:10]
    ref = xs.resolve_ref(r, guest, xs.compose_shared_id(owner, did))
    xs.record_shared_dispatch(r, ref, tid, cid, kconv_check=xs.new_kconv_check(kconv) if kconv else None)
    return tid, cid


def test_events_route_to_actor_and_verified_key_wakes():
    owner, guest, did = _ids()
    _register(owner, did)
    xs.grant(r, owner, did, guest)
    tk = _test_transport_key()
    tid, cid = _shared_task(owner, guest, did, KCONV)
    pub = xs.compose_shared_id(owner, did)
    events = [
        {"type": "task_started", "task_id": tid, "conversation_id": cid, "user_id": owner},
    ]
    _drive_executor(owner, did, events, tk)
    assert r.sismember(running_bg_tasks_key(guest, cid), tid)
    assert not r.exists(running_bg_tasks_key(owner, cid))
    assert (cid, tid) in get_running_bg_tasks_for_device(r, guest, pub)
    fin = {"type": "task_finished", "task_id": tid, "conversation_id": cid, "status": "exited",
           "exit_code": 0, "log_tail": "done", "k_conv_wire": _wire(tk, KCONV), "k_agent_wire": "FORGED"}
    ws, spawned, notified = _drive_executor(owner, did, [fin], tk)
    assert not r.sismember(running_bg_tasks_key(guest, cid), tid)
    ev = _pending(guest, cid)
    assert ev and ev[-1]["task_id"] == tid and ev[-1]["device_id"] == pub
    assert _pending(owner, cid) == []
    assert spawned == [(guest, cid, fin["k_conv_wire"], None)]  # 核对通过的 wire 放行；k_agent_wire 丢弃
    assert ("task_event_ack" in [m.get("type") for m in ws.sent])
    assert any(n[0] == guest and n[2] == pub for n in notified)


def test_wrong_or_forged_key_is_dropped_but_event_delivered():
    owner, guest, did = _ids()
    _register(owner, did)
    xs.grant(r, owner, did, guest)
    tk = _test_transport_key()
    tid, cid = _shared_task(owner, guest, did, KCONV)
    forged = {"type": "task_finished", "task_id": tid, "conversation_id": cid, "status": "exited",
              "exit_code": 0, "k_conv_wire": _wire(tk, os.urandom(32))}
    _, spawned, _ = _drive_executor(owner, did, [forged], tk)
    assert spawned == [(guest, cid, None, None)]  # 照常起（非加密对话可唤醒），但不带未核对的钥匙
    assert _pending(guest, cid)


@pytest.mark.parametrize("control", ["codex_control", "claude_control"])
def test_shared_native_completion_after_revoke_is_queued_without_wake(monkeypatch, control):
    owner, guest, did = _ids()
    _register(owner, did)
    xs.grant(r, owner, did, guest)
    tid, cid = _shared_task(owner, guest, did, KCONV)
    xs.revoke(r, owner, did, guest)
    tk = _test_transport_key()

    async def unexpected_wake(*args, **kwargs):
        pytest.fail("revoked shared task attempted to wake its spawner")

    monkeypatch.setattr(server, "_wake_spawner_for_subagent", unexpected_wake)
    event = {
        "type": "task_finished", control: True, "task_id": tid, "conversation_id": cid,
        "session_id": "session_" + tid, "turn_id": "turn_" + tid, "turn_sequence": 1,
        "execution_status": "completed", "subagent_track": "notify",
        "k_conv_wire": _wire(tk, KCONV),
    }
    ws, _, _ = _drive_executor(owner, did, [event], tk)
    assert any(item.get("type") == "task_event_ack" for item in ws.sent)
    assert [item["task_id"] for item in _pending(guest, cid)] == [tid]
    assert _pending(owner, cid) == []


def test_after_revoke_completion_delivered_without_wake():
    owner, guest, did = _ids()
    _register(owner, did)
    xs.grant(r, owner, did, guest)
    tk = _test_transport_key()
    tid, cid = _shared_task(owner, guest, did, KCONV)
    xs.revoke(r, owner, did, guest)
    fin = {"type": "task_finished", "task_id": tid, "conversation_id": cid, "status": "exited",
           "exit_code": 0, "k_conv_wire": _wire(tk, KCONV)}
    _, spawned, _ = _drive_executor(owner, did, [fin], tk)
    assert spawned == []
    assert _pending(guest, cid) and _pending(owner, cid) == []
    # 撤权后机器主人编一个 task_id 往被授权方对话里塞事件：不再按对话兜底 → 落在主人自己名下
    fake = {"type": "task_finished", "task_id": "forged_" + tid, "conversation_id": cid, "status": "exited"}
    _drive_executor(owner, did, [fake], tk)
    assert all(e["task_id"] != fake["task_id"] for e in _pending(guest, cid))


async def _noop_notify(*a: Any, **kw: Any) -> None:
    return None


def test_snapshot_and_disconnect_reap_shared_tasks():
    owner, guest, did = _ids()
    _register(owner, did)
    xs.grant(r, owner, did, guest)
    tid, cid = _shared_task(owner, guest, did, None)
    pub = xs.compose_shared_id(owner, did)
    _drive_executor(owner, did, [{"type": "task_started", "task_id": tid, "conversation_id": cid}])
    assert (cid, tid) in get_running_bg_tasks_for_device(r, guest, pub)
    # 重连快照里没有它（执行端重启过）→ 被授权方账下也熄灯
    _drive_executor(owner, did, [{"type": "task_snapshot", "running_task_ids": []}])
    assert (cid, tid) not in get_running_bg_tasks_for_device(r, guest, pub)
    assert not r.sismember(running_bg_tasks_key(guest, cid), tid)
    # 掉线宽限到期（sweeper 路径）：live=None 表示整机判死
    tid2, cid2 = _shared_task(owner, guest, did, None)
    _drive_executor(owner, did, [{"type": "task_started", "task_id": tid2, "conversation_id": cid2}])
    assert (cid2, tid2) in get_running_bg_tasks_for_device(r, guest, pub)
    with _Patched(_inbox_sse_notify_task_status=_noop_notify):
        _run(server._reap_shared_actor_tasks(owner, did, None, reason="disconnect_grace_expired"))
    assert (cid2, tid2) not in get_running_bg_tasks_for_device(r, guest, pub)



def test_maintenance_hold_preserves_running_shared_command(tmp_path, monkeypatch):
    from agent.conversation_system.store import due_executor_pending_deaths, mark_executor_pending_death
    from agent.tools.executor_reconcile import ExecutorReconciliationHold
    from scripts.account_peer_harness import isolated_http
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect

    monkeypatch.setattr(server.app.state, "redis_user", r, raising=False)
    registry = _load_registry_module().BgTaskRegistry(gc_interval_seconds=3600)
    owner, guest, did = _ids()
    _register(owner, did)
    xs.grant(r, owner, did, guest)
    tid, cid = _shared_task(owner, guest, did, None)
    pub = xs.compose_shared_id(owner, did)
    release_file = tmp_path / "release"
    hold = ExecutorReconciliationHold(release_file)
    token = server.issue_or_reuse_access_token(r, owner, "test executor")

    def authenticate(ws):
        ws.send(json.dumps({
            "type": "auth", "access_token": token, "device_id": did,
            "core_version": "99.0.0", "capabilities": ["executor.command.exec", ESCROW_CAP],
        }))
        assert json.loads(ws.recv(timeout=5))["type"] == "auth_ok"

    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
        stdin=subprocess.PIPE,
    ) as child:
        try:
            registry.register(task_id=tid, proc=child, log_path=tmp_path / "output", conversation_id=cid)
            with isolated_http(server.app) as base:
                ws = connect(base.replace("http:", "ws:") + "/api/ws/executor")
                authenticate(ws)
                started = registry._build_started_payload(tid)
                ws.send(json.dumps(started))
                assert json.loads(ws.recv(timeout=5))["type"] == "task_event_ack"
                assert r.sismember(running_bg_tasks_key(guest, cid), tid)
            with pytest.raises(ConnectionClosed) as disconnected:
                ws.recv(timeout=5)
            assert disconnected.value.rcvd.code == 1012
            ws.close()
            mark_executor_pending_death(r, owner, did, time.time() - 1)
            assert (owner, did) in due_executor_pending_deaths(r, time.time())
            _run(server._sweep_disconnected_executors(hold, 600))
            release_file.touch()
            with pytest.raises(ValueError, match="fresh"):
                ExecutorReconciliationHold(release_file)
            _run(server._sweep_disconnected_executors(hold, 601))
            _run(server._sweep_disconnected_executors(hold, 690))
            assert child.poll() is None
            assert r.sismember(running_bg_tasks_key(guest, cid), tid)
            assert (cid, tid) in get_running_bg_tasks_for_device(r, guest, pub)

            reconnect_events: List[Dict[str, Any]] = []
            registry.set_async_event_sender(reconnect_events.append)
            with isolated_http(server.app) as base:
                with connect(base.replace("http:", "ws:") + "/api/ws/executor") as ws:
                    authenticate(ws)
                    for event in reconnect_events:
                        ws.send(json.dumps(event))
                    # A start sent after the snapshot provides an ordering barrier on this socket.
                    ws.send(json.dumps(started))
                    assert json.loads(ws.recv(timeout=5))["type"] == "task_event_ack"
                    assert json.loads(ws.recv(timeout=5))["type"] == "task_event_ack"
                    assert r.sismember(running_bg_tasks_key(guest, cid), tid)
                    assert child.poll() is None
        finally:
            if child.stdin is not None:
                child.stdin.close()
            try:
                assert registry.wait_task(tid, timeout_seconds=5)["exit_code"] == 0
            finally:
                child.wait(timeout=10)
                registry._shutdown_event.set()

    finished = registry._build_finished_payload(tid)
    _drive_executor(owner, did, [finished, finished])
    assert not r.sismember(running_bg_tasks_key(guest, cid), tid)
    assert len([event for event in _pending(guest, cid) if event["task_id"] == tid]) == 1

    stale_tid, stale_cid = _shared_task(owner, guest, did, None)
    _drive_executor(owner, did, [{"type": "task_started", "task_id": stale_tid, "conversation_id": stale_cid}])
    mark_executor_pending_death(r, owner, did, time.time() - 1)
    assert r.sismember(running_bg_tasks_key(guest, stale_cid), stale_tid)
    with _Patched(_inbox_sse_notify_task_status=_noop_notify):
        _run(server._sweep_disconnected_executors(hold, 691))
    assert not r.sismember(running_bg_tasks_key(guest, stale_cid), stale_tid)
    assert (owner, did) not in due_executor_pending_deaths(r, time.time())


def test_terminal_forward_and_revoke_closes_guest_channels():
    owner, guest, did = _ids()
    _register(owner, did)
    xs.grant(r, owner, did, guest)
    pub = xs.compose_shared_id(owner, did)
    term_id = "term" + uuid.uuid4().hex[:12]

    class _Client:
        def __init__(self):
            self.sent: List[Any] = []
            self.closed = False

        async def send_json(self, p):
            self.sent.append(p)

        async def close(self):
            self.closed = True

    client_ws = _Client()
    q: "asyncio.Queue[str]" = asyncio.Queue()
    from collections import deque
    server._terminal_routes[term_id] = {
        "user_id": guest, "device_id": pub, "owner": owner, "raw_device_id": did,
        "clients": [{"ws": client_ws, "queue": q}], "pending": deque(), "await_output": None,
    }
    # 执行端回包按 (owner, raw did) 对账 → 送达被授权方客户端
    _run(server._terminal_forward_to_client(owner, did, {"type": "term_output", "term_id": term_id, "data_b64": "eA=="}))
    assert q.qsize() == 1
    # 以被授权方身份（组合 id）伪装成执行端回包 → 丢弃
    _run(server._terminal_forward_to_client(guest, pub, {"type": "term_output", "term_id": term_id}))
    assert q.qsize() == 1
    owner_ws = _OwnerWS()
    _with_ws(owner, did, owner_ws)
    tid, _ = _shared_task(owner, guest, did, KCONV)
    try:
        async def _revoke_then_settle():
            res = await server.revoke_local_executor_share(did, guest, user_id=owner)
            await asyncio.sleep(0.05)  # 终端客户端在后台关闭（撤权请求本身不等握手）
            return res

        out = _run(_revoke_then_settle())
    finally:
        server._executor_ws_connections.pop((owner, did), None)
    assert out["revoked"] is True and out["closed_terminals"] == 1
    assert out["background_tasks"] == "not_stopped"
    assert client_ws.closed and term_id not in server._terminal_routes
    types = [m.get("type") for m in owner_ws.sent]
    assert "term_detach" in types and "cancel_tool" not in types  # 不强杀
    forget = [m for m in owner_ws.sent if m.get("type") == "conv_keys_forget"]
    assert forget and tid in forget[0]["task_ids"]


# ── 跨组件联调：服务端下发 ↔ 真实执行端任务表 ↔ 服务端回传处理 ─────────────────

_BTR_PATH = os.path.join(_ROOT, "FlopsDesktop", "python_core", "executor", "bg_task_registry.py")


def _load_registry_module():
    if not os.path.exists(_BTR_PATH):
        pytest.skip("FlopsDesktop submodule not checked out")
    desktop_root = os.path.join(_ROOT, "FlopsDesktop")
    if desktop_root not in sys.path:
        sys.path.append(desktop_root)  # bg_task_registry 依赖 python_core.shared.device_attribution（纯标准库）
    spec = importlib.util.spec_from_file_location("bg_task_registry_xshare", _BTR_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _executor_side_finish(btr: Any, run_tool: Dict[str, Any], tk: Any, *, new_core: bool) -> List[Dict[str, Any]]:
    """按执行端真实逻辑处理一条 run_tool：new_core 时接收 k_conv_escrow（remote.py 的过滤规则），
    登记进真实 BgTaskRegistry，完成后构造 task_finished；再构造一次模拟重连重发。"""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    reg = btr.BgTaskRegistry(gc_interval_seconds=3600)
    pub_pem = tk.public_pem

    def wrap(k: bytes) -> str:  # == srp_client.wrap_kconv_for_wire
        pub = serialization.load_pem_public_key(pub_pem.encode())
        return base64.b64encode(pub.encrypt(k, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                                                            algorithm=hashes.SHA256(), label=None))).decode()

    if new_core:
        reg.set_escrow_wrapper(wrap)
    escrow = ""
    if new_core and run_tool.get("tool_name") == "local_exec_command":
        escrow = str(run_tool.get("k_conv_escrow") or "")
    tid = run_tool["task_id"]
    reg._tasks[tid] = {
        "task_id": tid, "pid": 0, "status": "exited", "exit_code": 0, "started_at_ts": time.time(),
        "ended_at": "", "runtime_seconds": 1, "log_path": "", "kind": "command",
        "conversation_id": run_tool.get("conversation_id", ""), "user_id": "owner-session",
        "device_id": "", "_k_conv_blob": str(run_tool.get("k_conv_blob") or ""), "_k_agent_blob": "",
        "_k_conv_escrow": escrow, "_k_conv_escrow_wire": "",
        "_proc": None, "_finished_event": threading.Event(), "_finished_emitted": False,
    }
    try:
        first = reg._build_finished_payload(tid)
        again = reg._build_finished_payload(tid)  # 重连重发
        assert reg._tasks[tid]["_k_conv_escrow"] == ""  # 明文不会在任务记录里留到重发
        return [first, again]
    finally:
        reg._shutdown_event.set()
        reg._tasks.clear()


@pytest.mark.parametrize("new_core", [True, False])
def test_end_to_end_with_real_executor_registry(new_core: bool):
    btr = _load_registry_module()
    owner, guest, did = _ids()
    caps = ["executor.command.exec"] + ([ESCROW_CAP] if new_core else [])
    _register(owner, did, caps=caps)
    xs.grant(r, owner, did, guest)
    pub = xs.compose_shared_id(owner, did)
    tk = _test_transport_key()
    cid = "e2e_" + uuid.uuid4().hex[:10]
    tid = uuid.uuid4().hex
    ws = _OwnerWS({"ok": True, "background": True, "task_id": tid})
    _with_ws(owner, did, ws)
    from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
    tok = set_active_kconv(KCONV)
    try:
        escrow = server._shared_conv_key_escrow(cid, caps)
        assert (escrow == KCONV) is new_core
        _run(server._send_run_tool_and_wait_stream(
            user_id=guest, device_id=pub, task_id=tid, tool_name="local_exec_command",
            arguments={"command": "sleep 1", "background": True}, stream_sink=None,
            timeout_seconds=5, conversation_id=cid, k_conv_escrow=escrow,
        ))
    finally:
        clear_active_kconv(tok)
        server._executor_ws_connections.pop((owner, did), None)
    run_tool = ws.sent[0]
    assert ("k_conv_escrow" in run_tool) is new_core
    finished = _executor_side_finish(btr, run_tool, tk, new_core=new_core)
    assert ("k_conv_wire" in finished[0]) is new_core
    assert finished[0].get("k_conv_wire") == finished[1].get("k_conv_wire")
    _, spawned, _ = _drive_executor(owner, did, finished, tk)  # 两条：首发 + 重连重发（dedup）
    assert len(spawned) == 1
    uid, scid, kcw, _ = spawned[0]
    assert (uid, scid) == (guest, cid)
    if new_core:
        from flops_agent.crypto import decrypt_with_transport_priv
        assert decrypt_with_transport_priv(tk, base64.b64decode(kcw)) == KCONV
    else:
        assert kcw is None  # 老 Core：无钥匙 → 加密对话不会被自主起 run（事件已入队）
    assert len([e for e in _pending(guest, cid) if e["task_id"] == tid]) == 1


@pytest.mark.parametrize("native", [False, True])
def test_explicit_interrupt_queues_actual_failure_for_quiet_parent(native):
    owner, _, did = _ids()
    _register(owner, did)
    tid, other, cid, sid = (uuid.uuid4().hex for _ in range(4))
    from agent.tools.subagent.data import record_codex_receipt
    from agent.conversation_system.store import set_subagent_task_assoc

    event = {
        "type": "task_finished", "task_id": tid, "conversation_id": cid,
        "status": "killed", "exit_code": 143, "agent_ok": False,
        "terminal_error": {"code": "user_interrupted", "message": "Fixture interrupted."},
        "execution_status": "interrupted", "kind": "subagent", "session_id": sid,
        "subagent_kind": "codex" if native else "cursor", "subagent_track": "none",
        **({"codex_control": True, "turn_id": "turn-fixture", "turn_sequence": 1} if native else {}),
    }
    if native:
        waiting = record_codex_receipt(r, owner, did, cid, {
            **event, "task_id": other, "execution_status": "running", "turn_id": "new-turn",
            "turn_sequence": 2,
        })
        assert not waiting["finished"]
    else:
        set_subagent_task_assoc(r, owner, tid, {
            "kind": "cursor", "track": "none", "device_id": did, "session_id": sid,
            "spawner_conversation_id": cid,
        })
        r.sadd(f"subagent_session_tasks:{owner}:{sid}", other)
        r.sadd(running_bg_tasks_key(owner, cid), other)
    tk = _test_transport_key()
    ws, spawned, _ = _drive_executor(owner, did, [event, event], tk)
    queued = _pending(owner, cid)
    assert len(queued) == 1 and queued[0]["task_id"] == tid
    assert queued[0]["status"] == "failed" and queued[0]["terminal_error"]["code"] == "user_interrupted"
    assert r.sismember(running_bg_tasks_key(owner, cid), other)
    assert not spawned
    assert any(message.get("type") == "task_event_ack" for message in ws.sent)


def test_startup_interrupt_without_session_id_is_routed_and_deduplicated():
    owner, _, did = _ids()
    _register(owner, did)
    tid, cid = (uuid.uuid4().hex for _ in range(2))
    event = {
        "type": "task_finished", "task_id": tid, "conversation_id": cid,
        "status": "exited", "exit_code": 130, "agent_ok": False,
        "execution_status": "interrupted", "kind": "subagent",
        "subagent_kind": "agy", "subagent_track": "none",
        "terminal_error": {"code": "user_interrupted", "message": "Startup interrupted.", "source": "executor"},
        "delivery": {"status": "not_delivered", "phase": "startup"},
    }
    tk = _test_transport_key()
    ws, spawned, _ = _drive_executor(owner, did, [event, event], tk)
    [notice] = _pending(owner, cid)
    assert notice["status"] == "failed" and notice["task_id"] == tid
    assert notice["terminal_error"]["code"] == "user_interrupted"
    assert notice["delivery"]["phase"] == "startup" and not notice["session_id"]
    assert not spawned
    assert any(item.get("type") == "task_event_ack" for item in ws.sent)

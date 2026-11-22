"""执行端共享 · 隔离端到端验收（无外部服务、无真实账号）。

拓扑：TestSandbox（一次性 Redis/SQLite/传输密钥）里起真实 uvicorn（lifespan off，不启后台循环），
真实 TCP WebSocket；执行端用**真实**的 FlopsDesktop python_core 代码（ExecutorRemote.run_ws_loop +
RuntimeService._handle_ws_run_tool + BgTaskRegistry + srp_client 包 wire），后台命令是真实子进程。
只替换会碰外部世界的点：唤醒入口（真实会调 LLM）记录调用不执行；内核 keyring 换内存实现
（keyring 按 Linux 账号与线上服务共用，测试不得写入）；执行端 outbox 指到临时目录。

老版本兼容另用子进程跑**未改动的老 python_core**（git 取 4053696c）连同一台隔离服务。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[2]
DESKTOP = ROOT / "FlopsDesktop"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))
if DESKTOP.is_dir():
    sys.path.insert(0, str(DESKTOP))

pytestmark = pytest.mark.skipif(not (DESKTOP / "python_core" / "executor" / "remote.py").exists(),
                                reason="FlopsDesktop submodule not checked out")

CLI_PROXY_ENV = {k: os.environ[k] for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy") if k in os.environ}

OLD_CORE_COMMIT = "4053696c"  # 共享功能之前的 FlopsDesktop master


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait(pred: Callable[[], Any], timeout: float = 15.0, what: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError(f"timeout waiting for {what}")


class _FakeKeystash:
    def __init__(self) -> None:
        self.data: Dict[str, bytes] = {}

    def put(self, name: str, value: bytes, ttl_seconds: Any = None) -> bool:
        self.data[name] = bytes(value)
        return True

    def peek(self, name: str) -> Optional[bytes]:
        return self.data.get(name)

    def take(self, name: str) -> Optional[bytes]:
        return self.data.pop(name, None)

    def evict(self, name: str) -> None:
        self.data.pop(name, None)


class Harness:
    """隔离服务 + 账号 + token；可停可再起（模拟服务端热重载/断线）。"""

    def __init__(self, monkeypatch: Any, tmp: Path):
        import server
        import uvicorn
        from redis import Redis
        from infra import redis_clients
        from agent.tools import executor_routing

        self.server = server
        self.uvicorn = uvicorn
        self.tmp = tmp
        self.r = Redis(db=7, decode_responses=True)
        rb = Redis(db=7)
        for mod in (server, redis_clients, executor_routing):
            monkeypatch.setattr(mod, "redis_client_user", self.r)
        server.app.state.redis_user = rb
        self.spawned: List[tuple] = []
        self.woken: List[tuple] = []

        async def fake_spawn(uid: str, cid: str, kcw: Any = None, kaw: Any = None, **kw: Any) -> None:
            self.spawned.append((uid, cid, kcw, kaw))

        async def fake_wake(uid: str, cid: str, **kw: Any) -> None:
            self.woken.append((uid, cid, kw))

        monkeypatch.setattr(server, "_maybe_spawn_background_run_for_task", fake_spawn)
        monkeypatch.setattr(server, "_wake_spawner_for_subagent", fake_wake)
        self.keystash = _FakeKeystash()
        monkeypatch.setattr(server, "_keystash", self.keystash)
        sfx = uuid.uuid4().hex[:8]
        self.owner, self.guest, self.stranger = f"owner_{sfx}", f"guest_{sfx}", f"stranger_{sfx}"
        self.tokens: Dict[str, str] = {}
        for uid in (self.owner, self.guest, self.stranger):
            tok = "tok_" + uuid.uuid4().hex
            rb.set(f"access_token_lookup:{tok}", uid)
            rb.set(f"access_token:{uid}:{tok}", "1")
            self.r.set(f"user:{uid}", json.dumps({"id": uid}))
            self.tokens[uid] = tok
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._srv: Any = None
        self._thread: Optional[threading.Thread] = None

    # ── 服务生命周期 ──
    def start(self) -> None:
        cfg = self.uvicorn.Config(self.server.app, host="127.0.0.1", port=self.port, lifespan="off",
                                  log_level="warning", ws_ping_interval=None)
        srv = self.uvicorn.Server(cfg)
        ready = threading.Event()

        def run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.loop = loop
            # 进程级 asyncio 锁绑定到本 loop（同进程其它测试的 loop 已关）
            self.server._executor_ws_lock = asyncio.Lock()
            self.server._terminal_routes_lock = asyncio.Lock()
            from agent.tools import executor_routing as er
            er._executor_inflight_lock = asyncio.Lock()
            ready.set()
            loop.run_until_complete(srv.serve())

        self._srv = srv
        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        ready.wait(5)
        _wait(lambda: srv.started, 15, "uvicorn start")

    def stop(self) -> None:
        if self._srv is None:
            return
        self._srv.should_exit = True
        self._srv.force_exit = True
        if self._thread:
            self._thread.join(15)
        self._srv = None

    def call(self, coro_fn: Callable[[], Any], timeout: float = 30.0) -> Any:
        """在服务的事件循环里执行一段协程（等价于一次服务端内部调用）。"""
        assert self.loop is not None
        return asyncio.run_coroutine_threadsafe(coro_fn(), self.loop).result(timeout)

    def http(self, method: str, path: str, uid: str, body: Any = None) -> Any:
        import httpx
        with httpx.Client(base_url=self.base, trust_env=False, timeout=30) as c:
            return c.request(method, path, json=body, headers={"Authorization": f"Bearer {self.tokens[uid]}"})


class Executor:
    """真实执行端代码（当前工作树的 python_core）以 owner 身份连隔离服务。"""

    def __init__(self, h: Harness, monkeypatch: Any, device_id: str, caps: List[str]):
        from python_core.shared.service import runtime_service
        from python_core.executor import result_outbox, remote as remote_mod, bg_task_registry as btr
        from python_core.executor.remote import ExecutorRemote
        from python_core.client import srp_client
        from types import SimpleNamespace

        self.h = h
        self.device_id = device_id
        self.workspace = h.tmp / f"ws_{device_id}"
        self.workspace.mkdir()
        self.registry = btr.BgTaskRegistry(gc_interval_seconds=3600)
        self.outbox = result_outbox.ResultOutbox(h.tmp / f"outbox_{device_id}.sqlite")
        monkeypatch.setattr(result_outbox, "get_outbox", lambda: self.outbox)
        monkeypatch.setattr(remote_mod, "get_outbox", lambda: self.outbox)
        monkeypatch.setattr(runtime_service, "get_bg_task_registry", lambda: self.registry)
        monkeypatch.setattr(btr, "get_registry", lambda: self.registry)
        monkeypatch.setattr(srp_client, "_transport_pubkey_pem", None)
        cfg = {"device_id": device_id, "device_name": f"Linux-{device_id}", "workspace_root": str(self.workspace),
               "allow_paths_outside_workspace": False, "allowed_commands": []}
        session = SimpleNamespace(user_id=h.owner, access_token=h.tokens[h.owner], server_base_url=h.base,
                                  device_id=device_id, k_user_base64="")
        self.runtime = runtime_service.RuntimeService(SimpleNamespace(load=lambda: session,
                                                                      _file=h.tmp / f"session_{device_id}.json"),
                                                      SimpleNamespace(load=lambda: dict(cfg)))
        base = h.base

        def escrow_wrapper(k: bytes) -> str:  # 与 runtime_service 里 WS 建连时注册的实现一致
            return srp_client.wrap_kconv_for_wire(k, srp_client.fetch_transport_pubkey(base, device_id))

        self.registry.set_escrow_wrapper(escrow_wrapper)
        self.run_tools: List[Dict[str, Any]] = []
        self.terminal_msgs: List[Dict[str, Any]] = []
        self.connected = threading.Event()
        self.stop_event = threading.Event()
        remote = ExecutorRemote()

        def on_run_tool(send_chunk, task_id, tool_name, arguments, send_meta=None, conversation_id="", **kw):
            self.run_tools.append({"task_id": task_id, "tool_name": tool_name, "arguments": dict(arguments),
                                   "conversation_id": conversation_id})
            return self.runtime._handle_ws_run_tool(send_chunk, task_id, tool_name, arguments, send_meta,
                                                    conversation_id, **kw)

        def loop() -> None:
            remote.run_ws_loop(
                base_url=base, access_token=h.tokens[h.owner], user_id=h.owner, device_id=device_id,
                device_name=f"Linux-{device_id}", workspace_root=str(self.workspace), capabilities=caps,
                on_run_tool=on_run_tool, stop_event=self.stop_event,
                on_connected=self.connected.set, on_disconnected=lambda e: self.connected.clear(),
                set_async_event_sender=self.registry.set_async_event_sender,
                on_terminal_message=self.terminal_msgs.append,
                resolve_file_path=self.runtime._resolve_workspace_path,
            )

        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()
        _wait(lambda: self._online(), 20, "executor online")

    def _online(self) -> bool:
        raw = self.h.r.get(f"local_executor:{self.h.owner}:{self.device_id}")
        return bool(raw and json.loads(raw).get("ws_connected"))

    def close(self) -> None:
        self.stop_event.set()
        self.registry.set_async_event_sender(None)
        with self.registry._lock:
            for rec in self.registry._tasks.values():
                p = rec.get("_proc")
                try:
                    if p is not None and p.poll() is None:
                        p.kill()
                except Exception:
                    pass
            self.registry._tasks.clear()
        self.registry._shutdown_event.set()


@pytest.fixture
def harness(monkeypatch, tmp_path):
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    # 执行端会写 ~/.flops/tasks 日志、登录 shell 读 ~ 下配置：全部指到临时 HOME，不碰本机真实目录。
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    h = Harness(monkeypatch, tmp_path)
    h.start()
    yield h
    h.stop()


def _decrypt_wire(h: Harness, wire: str) -> bytes:
    from flops_agent.crypto import decrypt_with_transport_priv
    return decrypt_with_transport_priv(h.server.TRANSPORT_KEY, base64.b64decode(wire))


def _pending(h: Harness, uid: str, cid: str) -> List[Dict[str, Any]]:
    return [json.loads(x) for x in h.r.lrange(f"pending_task_events:{uid}:{cid}", 0, -1)]


def _invoke_tool(h: Harness, uid: str, cid: str, name: str, args: Dict[str, Any], kconv: Optional[bytes]) -> Dict[str, Any]:
    """以服务端 agent 工具路径（_execute_via_executor）调用；kconv 非空 = 加密对话 run 内（contextvar 有钥）。"""
    from agent.tools.tool_routing import _required_domain_for_local_executor_tool
    from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv
    dom = _required_domain_for_local_executor_tool(name)

    async def go() -> Any:
        tok = set_active_kconv(kconv) if kconv else None
        try:
            return await h.server._execute_via_executor(
                None, function_name=name, arguments=dict(args), tool_domains=[dom] if dom else [],
                user_id=uid, conversation_id=cid, stream_sink=lambda *_a, **_k: None)
        finally:
            if tok is not None:
                clear_active_kconv(tok)

    return h.call(go, 60)


def _new_conv(h: Harness, uid: str, encrypted: bool) -> str:
    cid = "conv_" + uuid.uuid4().hex[:12]
    meta: Dict[str, Any] = {"id": cid, "encrypted": encrypted}
    if encrypted:
        meta["k_conv_blob"] = "GUEST-K_USER-WRAPPED-BLOB"
    h.r.set(f"conversation:{uid}:{cid}", json.dumps(meta))
    return cid


# ─────────────────────────────────────────────────────────────────────────────


def test_live_sharing_end_to_end(harness: Harness, monkeypatch, capfd):
    h = harness
    from agent.tools import executor_sharing as xs
    did = "dev_" + uuid.uuid4().hex[:10]
    caps = ["executor.command.exec", "executor.command.background", "executor.files.read", "executor.files.list",
            "executor.task.list", "executor.task.detail", "executor.terminal", "executor.browser",
            "executor.browser.shared_tabs.v2", "executor.files.read_stream.v1", xs.CONV_KEY_ESCROW_CAPABILITY]
    ex = Executor(h, monkeypatch, did, caps)
    pub = xs.compose_shared_id(h.owner, did)
    K = os.urandom(32)
    try:
        # ── 1. 未授权：列表看不到、所有入口拿不到、没有任何 run_tool 到达执行端 ──
        assert all(d["device_id"] != pub for d in h.http("GET", "/api/local_executor/devices", h.guest).json()["devices"])
        before = len(ex.run_tools)
        unauth = _entry_matrix(h, pub)
        assert all(code >= 400 for code in unauth.values()), unauth
        res = _invoke_tool(h, h.guest, _new_conv(h, h.guest, False), "local_list_files", {"path": ".", "device_id": pub}, None)
        assert res.get("success") is False
        assert len(ex.run_tools) == before, "unauthorised caller reached the executor"

        # ── 2. 授权（主账号）；被授权方列表带 shared，浏览器能力被摘掉；第三人不受影响 ──
        assert h.http("POST", f"/api/local_executor/devices/{did}/shares", h.owner, {"user_id": h.guest}).status_code == 200
        mine = {d["device_id"]: d for d in h.http("GET", "/api/local_executor/devices", h.guest).json()["devices"]}
        assert mine[pub]["shared"] is True and mine[pub]["owner_user_id"] == h.owner and mine[pub]["online"] is True
        assert not any(c.startswith("executor.browser") for c in mine[pub]["capabilities"])
        assert all(d["device_id"] != pub for d in h.http("GET", "/api/local_executor/devices", h.stranger).json()["devices"])
        own = {d["device_id"]: d for d in h.http("GET", "/api/local_executor/devices", h.owner).json()["devices"]}
        assert [g["user_id"] for g in own[did]["shared_with"]] == [h.guest]

        # ── 3. 不能转授：组合 id 403、原始 id 404；也不能改名 / 管理授权 ──
        assert h.http("POST", f"/api/local_executor/devices/{pub}/shares", h.guest, {"user_id": h.stranger}).status_code == 403
        assert h.http("POST", f"/api/local_executor/devices/{did}/shares", h.guest, {"user_id": h.stranger}).status_code == 404
        assert h.http("PATCH", f"/api/local_executor/devices/{pub}", h.guest, {"device_name": "x"}).status_code == 404
        assert h.http("GET", f"/api/local_executor/devices/{did}/shares", h.guest).status_code == 404
        assert not xs.is_granted(h.r, h.owner, did, h.stranger)
        # 第三人拿组合 id 仍然什么都拿不到
        before = len(ex.run_tools)
        assert all(code >= 400 for code in _entry_matrix(h, pub, uid=h.stranger).values())
        assert len(ex.run_tools) == before

        # ── 4. 被授权方正常使用：HTTP 入口 + agent 工具；执行端只见原始 device_id ──
        (ex.workspace / "hello.txt").write_text("hi")
        rf = h.http("POST", "/api/cocoder/read_file", h.guest, {"device_id": pub, "path": "hello.txt"})
        assert rf.status_code == 200, rf.text
        assert ex.run_tools[-1]["tool_name"] == "local_read_file"
        assert ex.run_tools[-1]["arguments"].get("device_id") in (None, did)
        from urllib.parse import quote
        fs = h.http("GET", f"/api/cocoder/file_stream?device_id={quote(pub)}&path=hello.txt", h.guest)
        assert fs.status_code == 200 and fs.content == b"hi", (fs.status_code, fs.text[:200])
        plain_cid = _new_conv(h, h.guest, False)
        lst = _invoke_tool(h, h.guest, plain_cid, "local_list_files", {"path": ".", "device_id": pub}, None)
        assert lst.get("device_id") == pub and lst.get("executor_shared") is True, lst

        # ── 5. 浏览器不共享：HTTP 入口 403、agent 工具拒绝，执行端收不到任何 local_browser_* ──
        for path, body in (("/api/cobrowser/exec", {"device_id": pub, "conversation_id": plain_cid, "command": "tab.list", "args": {}}),
                           ("/api/cobrowser/windows/open", {"device_id": pub, "conversation_id": plain_cid, "url": "https://example.com"}),
                           ("/api/cobrowser/shared_tabs/open", {"device_id": pub, "conversation_id": plain_cid, "url": "https://example.com"})):
            assert h.http("POST", path, h.guest, body).status_code == 403, path
        br = _invoke_tool(h, h.guest, plain_cid, "local_browser_navigate", {"device_id": pub, "url": "https://example.com"}, None)
        assert br.get("success") is False
        assert not any(t["tool_name"].startswith("local_browser") for t in ex.run_tools)

        # ── 6. 加密对话后台命令：执行端暂存该对话 K_conv → 完成回传 wire → 服务端核对 → 唤醒发起方 ──
        enc_cid = _new_conv(h, h.guest, True)
        out = _invoke_tool(h, h.guest, enc_cid, "local_exec_command",
                           {"command": "sleep 1; echo shared-done", "background": True, "device_id": pub,
                            "description": "shared bg"}, K)
        assert out.get("ok") is True and out.get("background") is True, out
        tid = out["task_id"]
        rt = next(t for t in ex.run_tools if t["task_id"] == tid)
        assert "_k_conv_escrow" not in rt["arguments"]  # 密钥直接进入内存任务登记，不经工具参数
        assert "_k_conv_blob" not in rt["arguments"]  # 发起方 K_user 包裹 blob 不下发
        assert K.hex() not in json.dumps(out) and base64.b64encode(K).decode() not in json.dumps(out)
        spawn = _wait(lambda: [s for s in h.spawned if s[1] == enc_cid], 20, "wake for encrypted conv")[0]
        assert spawn[0] == h.guest and spawn[2] and _decrypt_wire(h, spawn[2]) == K
        rec = ex.registry._tasks[tid]
        assert rec["_k_conv_escrow"] == "" and rec["_k_conv_escrow_wire"]  # 明文已丢，只剩只有服务端能开的 wire
        ev = _pending(h, h.guest, enc_cid)
        assert ev and ev[-1]["task_id"] == tid and ev[-1]["device_id"] == pub
        assert _pending(h, h.owner, enc_cid) == []
        assert not h.r.sismember(f"running_bg_tasks:{h.guest}:{enc_cid}", tid)

        # ── 7. 非加密对话：不下发任何密钥，照常唤醒 ──
        out2 = _invoke_tool(h, h.guest, plain_cid, "local_exec_command",
                            {"command": "echo plain", "background": True, "device_id": pub}, None)
        rt2 = next(t for t in ex.run_tools if t["task_id"] == out2["task_id"])
        assert "_k_conv_escrow" not in rt2["arguments"]
        s2 = _wait(lambda: [s for s in h.spawned if s[1] == plain_cid], 20, "wake for plain conv")[0]
        assert s2[0] == h.guest and s2[2] is None

        # ── 8. 子 agent 完成回执路由到发起方（模拟执行端事件；真实 CLI 子 agent 未运行） ──
        _subagent_events_route_to_guest(h, ex, pub, did)

        # ── 9. 断线重连：任务在服务端下线期间完成 → 重连后重发 → 仍核对通过并唤醒 ──
        enc2 = _new_conv(h, h.guest, True)
        out3 = _invoke_tool(h, h.guest, enc2, "local_exec_command",
                            {"command": "sleep 2; echo after-reconnect", "background": True, "device_id": pub}, K)
        tid3 = out3["task_id"]
        _wait(lambda: h.r.sismember(f"running_bg_tasks:{h.guest}:{enc2}", tid3), 10, "task_started routed to guest")
        h.stop()  # 模拟服务端重载 / 断网
        _wait(lambda: ex.registry._tasks[tid3]["status"] != "running", 15, "task finished while offline")
        assert not any(s[1] == enc2 for s in h.spawned)
        h.start()
        s3 = _wait(lambda: [s for s in h.spawned if s[1] == enc2], 40, "wake after reconnect")[0]
        assert s3[0] == h.guest and _decrypt_wire(h, s3[2]) == K
        assert len([s for s in h.spawned if s[1] == enc2]) == 1  # 重放去重

        # ── 10. 撤权：新请求立即拒绝；终端通道关闭；执行端丢弃暂存密钥；后台任务不被强停 ──
        enc3 = _new_conv(h, h.guest, True)
        out4 = _invoke_tool(h, h.guest, enc3, "local_exec_command",
                            {"command": "sleep 8; echo post-revoke", "background": True, "device_id": pub}, K)
        tid4 = out4["task_id"]
        _wait(lambda: ex.registry._tasks.get(tid4, {}).get("_k_conv_escrow"), 10, "escrow held")
        term = _open_terminal(h, pub)
        _wait(lambda: any(m.get("type") == "term_open" for m in ex.terminal_msgs), 10, "term_open at executor")
        _t0 = time.monotonic()
        rv = h.http("DELETE", f"/api/local_executor/devices/{did}/shares/{h.guest}", h.owner)
        # 被授权方终端客户端此刻不读消息（不配合关闭握手）也不能拖住撤权
        assert time.monotonic() - _t0 < 6, f"revoke blocked {time.monotonic() - _t0:.1f}s"
        assert rv.status_code == 200 and rv.json()["revoked"] is True and rv.json()["background_tasks"] == "not_stopped"
        _wait(lambda: ex.registry._tasks[tid4]["_k_conv_escrow"] == "", 3, "executor dropped escrowed key")
        assert ex.registry._tasks[tid4]["status"] == "running"  # 未强停
        msgs = _drain_terminal(term)
        assert any(m.get("code") == "access_revoked" for m in msgs), msgs
        _wait(lambda: any(m.get("type") == "term_detach" for m in ex.terminal_msgs), 10, "term_detach")
        before = len(ex.run_tools)
        assert h.http("POST", "/api/cocoder/read_file", h.guest, {"device_id": pub, "path": "hello.txt"}).status_code >= 400
        assert all(code >= 400 for code in _entry_matrix(h, pub).values())
        assert len(ex.run_tools) == before
        assert all(d["device_id"] != pub for d in h.http("GET", "/api/local_executor/devices", h.guest).json()["devices"])
        # 撤权前启动的任务跑完：完成事件仍回到发起方，但不自动唤醒、不带钥匙
        _wait(lambda: any(e["task_id"] == tid4 for e in _pending(h, h.guest, enc3)), 30, "post-revoke completion delivered")
        done = next(e for e in _pending(h, h.guest, enc3) if e["task_id"] == tid4)
        assert done["exit_code"] == 0 and "post-revoke" in (done.get("log_tail") or "")  # 自然跑完，未被杀
        time.sleep(0.5)
        assert not any(s[1] == enc3 for s in h.spawned)
    finally:
        ex.close()
    out_err = capfd.readouterr()
    for blob in (K.hex(), base64.b64encode(K).decode()):
        assert blob not in out_err.out and blob not in out_err.err, "conversation key leaked to stdout/stderr"


def _entry_matrix(h: Harness, pub: str, uid: Optional[str] = None) -> Dict[str, int]:
    """所有接受 device_id 的 HTTP 执行端入口，用组合 id 各打一次，返回状态码。"""
    uid = uid or h.guest
    cid = "matrix_conv"
    posts = {
        "/api/cocoder/list_dirs": {"device_id": pub, "paths": ["."]},
        "/api/cocoder/search_files": {"device_id": pub, "query": "x"},
        "/api/cocoder/read_file": {"device_id": pub, "path": "hello.txt"},
        "/api/cocoder/read_files": {"device_id": pub, "paths": ["hello.txt"]},
        "/api/cocoder/write_file": {"device_id": pub, "path": "w.txt", "content": "x"},
        "/api/cocoder/stat_file": {"device_id": pub, "path": "hello.txt"},
        "/api/cocoder/disk_scan_start": {"device_id": pub, "path": "."},
        "/api/cocoder/disk_scan_snapshot": {"device_id": pub, "scan_id": "x"},
        "/api/cocoder/disk_scan_stop": {"device_id": pub, "scan_id": "x"},
        "/api/cocoder/disk_scan_delete": {"device_id": pub, "paths": ["w.txt"]},
        "/api/cocoder/preview_url": {"device_id": pub, "path": "hello.txt"},
        "/api/cocoder/media_info": {"device_id": pub, "path": "hello.txt"},
        "/api/cocoder/git_query": {"device_id": pub, "cwd": ".", "op": "status"},
        "/api/cocoder/exec_command": {"device_id": pub, "command": "echo hi", "conversation_id": cid},
        "/api/cobrowser/exec": {"device_id": pub, "conversation_id": cid, "command": "tab.list", "args": {}},
        "/api/skill-registry/install-to-executor": {"device_id": pub, "slug": "x"},
        "/api/skill-registry/uninstall-from-executor": {"device_id": pub, "skill_slug": "x"},
        "/api/tools/test": {"tool_name": "local_list_files", "arguments": {"device_id": pub, "path": "."}},
    }
    from urllib.parse import quote
    gets = [f"/api/local_executor/{pub}/bg_tasks", f"/api/local_executor/{pub}/bg_tasks/some_task",
            f"/api/cocoder/file_stream?device_id={quote(pub)}&path=hello.txt"]
    out: Dict[str, int] = {}
    for path, body in posts.items():
        out[path] = h.http("POST", path, uid, body).status_code
    for path in gets:
        out[path] = h.http("GET", path, uid).status_code
    return out


def _open_terminal(h: Harness, pub: str) -> Any:
    import websocket
    from urllib.parse import urlencode
    q = urlencode({"access_token": h.tokens[h.guest], "device_id": pub, "term_id": "termlive" + uuid.uuid4().hex[:8]})
    ws = websocket.create_connection(f"ws://127.0.0.1:{h.port}/api/ws/terminal?{q}", timeout=10, http_no_proxy=["*"])
    return ws


def _drain_terminal(ws: Any) -> List[Dict[str, Any]]:
    msgs: List[Dict[str, Any]] = []
    ws.settimeout(5)
    try:
        while True:
            raw = ws.recv()
            if not raw:
                break
            msgs.append(json.loads(raw))
    except Exception:
        pass
    return msgs


def _subagent_events_route_to_guest(h: Harness, ex: Executor, pub: str, did: str) -> None:
    """服务端为被授权方派发子 agent 时记的账（任务账 + 子 agent 关联，均在发起方名下），
    执行端（主人机器）随后发 task_finished(kind=subagent) 与 codex 回执：必须回到发起方并唤醒发起方对话。"""
    from agent.tools import executor_sharing as xs
    from agent.conversation_system.store import set_subagent_task_assoc
    cid = _new_conv(h, h.guest, True)
    tid = "sa_" + uuid.uuid4().hex[:10]
    ref = xs.resolve_ref(h.r, h.guest, pub)
    xs.record_shared_dispatch(h.r, ref, tid, cid, task_level=True)
    set_subagent_task_assoc(h.r, h.guest, tid, {"kind": "claude", "track": "notify", "session_id": "s1",
                                                "spawner_conversation_id": cid, "device_id": pub})
    ex.registry.emit_async_event({"type": "task_finished", "task_id": tid, "conversation_id": cid, "kind": "subagent",
                                  "subagent_track": "notify", "status": "exited", "exit_code": 0,
                                  "k_conv_wire": "FORGED-BY-MACHINE-OWNER"})
    w = _wait(lambda: [x for x in h.woken if x[1] == cid], 15, "subagent wake for guest")[0]
    assert w[0] == h.guest
    assert w[2].get("k_conv_wire") in (None, "")  # 主人机器带来的未核对钥匙被丢弃
    # codex 控制回执（turn 级）
    cid2 = _new_conv(h, h.guest, True)
    tid2 = "cx_" + uuid.uuid4().hex[:10]
    xs.record_shared_dispatch(h.r, ref, tid2, cid2, task_level=True)
    ex.registry.emit_async_event({"type": "task_finished", "task_id": tid2, "conversation_id": cid2,
                                  "codex_control": True, "status": "exited", "exit_code": 0, "session_id": "s2",
                                  "turn_id": "turn-1", "execution_status": "completed", "subagent_track": "notify",
                                  "k_conv_wire": "FORGED"})
    _wait(lambda: h.r.exists(f"subagent_task:{h.guest}:{tid2}"), 15, "codex receipt recorded under guest")
    assert not h.r.exists(f"subagent_task:{h.owner}:{tid2}")
    assert any(e.get("task_id") == tid2 for e in _pending(h, h.guest, cid2))
    _wait(lambda: [x for x in h.woken if x[1] == cid2], 15, "codex wake for guest")
    for x in h.woken:
        if x[1] == cid2:
            assert x[0] == h.guest and not x[2].get("k_conv_wire")


# ── 老版本 Core（共享功能之前）兼容：真实老代码子进程 ──────────────────────────


OLD_EXECUTOR_SCRIPT = r'''
import json, os, sys, threading, time, types
sys.path.insert(0, os.environ["OLD_DESKTOP"])
sys.path.append(os.environ["OLD_EXTRA_SITE"])  # websocket-client 在用户 site（HOME 已改到临时目录）
from python_core.executor import result_outbox, bg_task_registry as btr
from python_core.executor import remote as remote_mod
from python_core.shared.service import runtime_service
ob = result_outbox.ResultOutbox(os.environ["OLD_OUTBOX"])
result_outbox.get_outbox = lambda: ob
remote_mod.get_outbox = lambda: ob
reg = btr.BgTaskRegistry(gc_interval_seconds=3600)
runtime_service.get_bg_task_registry = lambda: reg
btr.get_registry = lambda: reg
ws_root = os.environ["OLD_WS"]
session = types.SimpleNamespace(user_id=os.environ["OLD_UID"], access_token=os.environ["OLD_TOK"],
                                server_base_url=os.environ["OLD_BASE"], device_id=os.environ["OLD_DID"], k_user_base64="")
cfg = {"device_id": os.environ["OLD_DID"], "device_name": "Linux-old", "workspace_root": ws_root,
       "allow_paths_outside_workspace": False, "allowed_commands": []}
from pathlib import Path
rt = runtime_service.RuntimeService(types.SimpleNamespace(load=lambda: session, _file=Path(ws_root) / "session.json"),
                                    types.SimpleNamespace(load=lambda: dict(cfg)))
seen = open(os.environ["OLD_SEEN"], "a")
def on_run_tool(send_chunk, task_id, tool_name, arguments, send_meta=None, conversation_id="", **kw):
    seen.write(json.dumps({"task_id": task_id, "tool_name": tool_name, "arg_keys": sorted(arguments)}) + "\n"); seen.flush()
    return rt._handle_ws_run_tool(send_chunk, task_id, tool_name, arguments, send_meta, conversation_id, **kw)
caps = json.loads(os.environ["OLD_CAPS"])
stop = threading.Event()
threading.Timer(float(os.environ.get("OLD_TTL", "40")), stop.set).start()
remote_mod.ExecutorRemote().run_ws_loop(base_url=os.environ["OLD_BASE"], access_token=os.environ["OLD_TOK"],
    user_id=os.environ["OLD_UID"], device_id=os.environ["OLD_DID"], device_name="Linux-old", workspace_root=ws_root,
    capabilities=caps, on_run_tool=on_run_tool, stop_event=stop, set_async_event_sender=reg.set_async_event_sender)
'''


def test_old_core_executor_compat(harness: Harness, tmp_path):
    h = harness
    from agent.tools import executor_sharing as xs
    old_root = tmp_path / "old_desktop"
    old_root.mkdir()
    arch = subprocess.run(["git", "-C", str(DESKTOP), "archive", OLD_CORE_COMMIT, "python_core"],
                          capture_output=True, check=False)
    if arch.returncode != 0:
        pytest.skip("old core commit unavailable in this checkout")
    subprocess.run(["tar", "-x", "-C", str(old_root)], input=arch.stdout, check=True)
    assert "conv_escrow" not in (old_root / "python_core/shared/service/runtime_service.py").read_text()
    # 老 Core 的真实能力位清单（不含 executor.keys.conv_escrow.v1）
    caps = ["executor.command.exec", "executor.command.background", "executor.files.read", "executor.task.list"]
    did = "old_" + uuid.uuid4().hex[:8]
    ws_root = tmp_path / "old_ws"
    ws_root.mkdir()
    seen = tmp_path / "old_seen.jsonl"
    script = tmp_path / "old_exec.py"
    script.write_text(OLD_EXECUTOR_SCRIPT)
    env = {**os.environ, "OLD_DESKTOP": str(old_root), "OLD_OUTBOX": str(tmp_path / "old_outbox.sqlite"),
           "OLD_WS": str(ws_root), "OLD_UID": h.owner, "OLD_TOK": h.tokens[h.owner], "OLD_BASE": h.base,
           "OLD_DID": did, "OLD_CAPS": json.dumps(caps), "OLD_SEEN": str(seen), "NO_PROXY": "*",
           "HOME": os.environ["HOME"], "OLD_EXTRA_SITE": str(Path(__import__("websocket").__file__).parents[1])}
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(k, None)
    proc = subprocess.Popen([sys.executable, "-E", str(script)], env=env, cwd=str(tmp_path),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        _wait(lambda: (json.loads(h.r.get(f"local_executor:{h.owner}:{did}") or "{}")).get("ws_connected"), 30,
              "old executor online")
        assert h.http("POST", f"/api/local_executor/devices/{did}/shares", h.owner, {"user_id": h.guest}).status_code == 200
        pub = xs.compose_shared_id(h.owner, did)
        (ws_root / "f.txt").write_text("old")
        assert h.http("POST", "/api/cocoder/read_file", h.guest, {"device_id": pub, "path": "f.txt"}).status_code == 200
        cid = _new_conv(h, h.guest, True)
        K = os.urandom(32)
        out = _invoke_tool(h, h.guest, cid, "local_exec_command",
                           {"command": "echo old-core", "background": True, "device_id": pub}, K)
        assert out.get("ok") is True, out
        _wait(lambda: any(e["task_id"] == out["task_id"] for e in _pending(h, h.guest, cid)), 20,
              "old core completion routed to guest")
        lines = [json.loads(x) for x in seen.read_text().splitlines()]
        bg = next(x for x in lines if x["task_id"] == out["task_id"])
        assert "_k_conv_escrow" not in bg["arg_keys"] and "_k_conv_blob" not in bg["arg_keys"]
        time.sleep(0.5)
        # 老 Core：服务端不下发密钥 → 加密对话不会被带钥唤醒（与设计一致：事件已入队，待发起方下一次带钥 run）
        assert not any(s[1] == cid and s[2] for s in h.spawned)
        assert _pending(h, h.owner, cid) == []
    finally:
        proc.kill()
        out_txt = proc.communicate(timeout=10)[0].decode("utf-8", "replace")
        print("OLD-CORE-OUTPUT:\n" + out_txt[-3000:])

@pytest.mark.parametrize("kind", ["codex", "claude"])
def test_real_shared_cli_subagent(harness: Harness, monkeypatch, kind: str):
    """Opt-in: exercise authenticated native CLI against isolated Flops state."""
    if os.environ.get("FLOPS_TEST_REAL_SUBAGENT") != "1":
        pytest.skip("requires authenticated Codex and Claude installations")
    h = harness
    from agent.tools import executor_sharing as xs
    from agent.tools.subagent.steering import CAPABILITY, CLAUDE_CAPABILITY

    for name, value in CLI_PROXY_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    source_home = Path(os.environ["FLOPS_TEST_CLI_AUTH_HOME"])
    home = Path.home()
    auth = source_home / (".codex/auth.json" if kind == "codex" else ".claude/.credentials.json")
    auth_copy = home / auth.relative_to(source_home)
    auth_copy.parent.mkdir(mode=0o700, exist_ok=True)
    shutil.copyfile(auth, auth_copy)
    auth_copy.chmod(0o600)
    monkeypatch.setenv("CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR", str(auth_copy.parent))
    if kind == "claude":
        monkeypatch.delenv("CLAUDECODE", raising=False)
    caps = [
        f"executor.{kind}.agent",
        CAPABILITY if kind == "codex" else CLAUDE_CAPABILITY,
        "executor.subagent.background", "executor.subagent.title.v1",
        xs.CONV_KEY_ESCROW_CAPABILITY, xs.SUBAGENT_KEY_ESCROW_CAPABILITY,
    ]
    did = "dev_" + uuid.uuid4().hex[:10]
    ex = Executor(h, monkeypatch, did, caps)
    pub = xs.compose_shared_id(h.owner, did)
    key = os.urandom(32)
    cid = _new_conv(h, h.guest, True)
    try:
        assert h.http("POST", f"/api/local_executor/devices/{did}/shares", h.owner, {"user_id": h.guest}).status_code == 200
        started = _invoke_tool(h, h.guest, cid, "subagent_start", {
            "agent_type": kind, "prompt": "Reply with SHARED_SUBAGENT_OK. Do not use tools.",
            "title": "Isolated shared executor test", "track": "notify",
            "device_id": pub, "cwd": str(ex.workspace),
        }, key)
        assert started.get("ok", started.get("success")), started
        task_id = started["task_id"]
        event = _wait(lambda: next((e for e in _pending(h, h.guest, cid)
                                    if e.get("task_id") == task_id), None), 90, f"{kind} completion")
        _, _, wake = _wait(lambda: next((x for x in h.woken if x[:2] == (h.guest, cid)), None),
                           10, f"{kind} wake")
        assert _decrypt_wire(h, wake["k_conv_wire"]) == key
        assert wake["k_agent_wire"] is None
        assert not _pending(h, h.owner, cid)
        assert event.get("agent_ok") is True and "SHARED_SUBAGENT_OK" in event.get("summary", ""), (
            event.get("terminal_error"), event.get("summary"), event.get("status"),
        )
    finally:
        ex.close()
        auth_copy.unlink(missing_ok=True)

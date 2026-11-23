#!/usr/bin/env python3
"""端口转发端到端验证：隔离的本地中继 + 两个 headless Core 测试身份 + 合成开发服务。

    python backend/tests/portfwd_e2e_harness.py            # 全部场景，结果打印成表，失败则非零退出
    python backend/tests/portfwd_e2e_harness.py --keep     # 保留临时目录（Core 日志）便于排查

完全隔离：
  - 中继跑在本进程（uvicorn，随机回环端口），Redis 走 TestSandbox 的临时 Unix socket。
    测试账号均为 ``pf_e2e_*`` 合成身份，凭据归属由测试夹具预先登记。
  - 每个 Core 是独立子进程：USERPROFILE / HOME / APPDATA 指向各自临时目录，Core 端口随机，
    session.json 里的服务器地址是一个不监听的回环端口（执行端 WS 连不上，无副作用）；WSL 保活
    在测试 Core 里关掉。现役 Core（18300）与 ~/.flops-desktop 不被触碰。
  - 只操作本脚本自己起的进程，按 PID 记录，先协作式 shutdown，超时才 terminate 自己的子进程。
  - CLI 用真实的 ``python_cli/flops_cli.py ports …``，与对应 Core 同一套环境变量（于是找到的是
    该测试 Core 的私有控制管道）。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import http.client
import json
import os
import shutil
import site
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"
DESKTOP = REPO / "FlopsDesktop"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(DESKTOP / "python_cli"))

import redis  # noqa: E402
import uvicorn  # noqa: E402
import websocket  # noqa: E402  (websocket-client)
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

import ports_cli  # noqa: E402
from scripts.test_sandbox import TestSandbox  # noqa: E402
from subsystems.port_relay_system import Limits, create_app  # noqa: E402
from subsystems.port_relay_system.pairing import RedisPairingAuthority  # noqa: E402
from subsystems.port_relay_system.protocol import SESSION_PATH  # noqa: E402

RESULTS: List[Tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    return bool(ok)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_until(pred: Callable[[], bool], timeout: float, step: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return pred()


# ====================================================================== 合成测试身份

class Accounts:
    def __init__(self, r: "redis.Redis[bytes]") -> None:
        self.r = r
        self.credentials: Dict[Tuple[str, str], str] = {}

    def verified_device(self, user_id: str, token: str) -> Optional[str]:
        return self.credentials.get((user_id, token))

    def login(self, user_id: str, device_id: str) -> str:
        token = uuid.uuid4().hex
        self.credentials[user_id, token] = device_id
        self.r.set(f"access_token:{user_id}:{token}", b"pf-e2e-device")
        self.r.set(f"access_token_lookup:{token}", user_id)
        self.r.sadd(f"local_executors:{user_id}", device_id)
        return token

    def logout(self, user_id: str, token: str) -> None:
        self.r.delete(f"access_token:{user_id}:{token}", f"access_token_lookup:{token}")


# ====================================================================== 合成开发服务

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
BLOCK = bytes((i * 7 + 3) % 251 for i in range(64 * 1024))


def big_digest(mb: int) -> str:
    h = hashlib.sha256()
    for _ in range(mb * 16):
        h.update(BLOCK)
    return h.hexdigest()


class DevServer:
    """HTTP/1.1 keep-alive、大响应体（统计已写出字节）、WebSocket /hmr（定时推送 + 回声）。"""

    def __init__(self) -> None:
        self.port = free_port()
        self.big_sent = 0
        self.hmr_open = 0
        self.loop = asyncio.new_event_loop()
        self._started = threading.Event()
        threading.Thread(target=self._run, daemon=True, name="devserver").start()
        self._started.wait(5)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)

        async def main() -> None:
            server = await asyncio.start_server(self._client, "127.0.0.1", self.port)
            self._started.set()
            async with server:
                await server.serve_forever()

        self.loop.run_until_complete(main())

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                line = await reader.readline()
                if not line:
                    return
                method, target, _ = line.decode("latin-1").split(" ", 2)
                headers: Dict[str, str] = {}
                while True:
                    h = await reader.readline()
                    if h in (b"\r\n", b"\n", b""):
                        break
                    k, v = h.decode("latin-1").split(":", 1)
                    headers[k.strip().lower()] = v.strip()
                body = b""
                if int(headers.get("content-length", "0")):
                    body = await reader.readexactly(int(headers["content-length"]))
                if target == "/hmr" and headers.get("upgrade", "").lower() == "websocket":
                    await self._websocket(reader, writer, headers)
                    return
                if target.startswith("/big"):
                    mb = int(target.split("mb=", 1)[1])
                    writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {mb * 1024 * 1024}\r\n"
                                 "Content-Type: application/octet-stream\r\n\r\n".encode())
                    for _ in range(mb * 16):
                        writer.write(BLOCK)
                        await writer.drain()
                        self.big_sent += len(BLOCK)
                    continue
                if method == "POST" and target == "/echo":
                    payload = body
                else:
                    payload = f"hello from devserver {method} {target}".encode()
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                             + str(len(payload)).encode() + b"\r\n\r\n" + payload)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, ValueError, OSError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _websocket(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                         headers: Dict[str, str]) -> None:
        accept = base64.b64encode(hashlib.sha1((headers["sec-websocket-key"] + WS_GUID).encode()).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        await writer.drain()
        self.hmr_open += 1

        def frame(op: int, data: bytes) -> bytes:
            n = len(data)
            head = bytes([0x80 | op]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n))
            return head + data

        async def pusher() -> None:
            i = 0
            while True:
                await asyncio.sleep(0.1)
                i += 1
                writer.write(frame(1, f"hmr:update:{i}".encode()))
                await writer.drain()

        task = asyncio.ensure_future(pusher())
        try:
            while True:
                b1, b2 = await reader.readexactly(2)
                op, n = b1 & 0x0F, b2 & 0x7F
                if n == 126:
                    (n,) = struct.unpack(">H", await reader.readexactly(2))
                elif n == 127:
                    (n,) = struct.unpack(">Q", await reader.readexactly(8))
                mask = await reader.readexactly(4) if b2 & 0x80 else b"\0\0\0\0"
                data = bytes(c ^ mask[i % 4] for i, c in enumerate(await reader.readexactly(n)))
                if op == 8:
                    writer.write(frame(8, data[:2]))
                    await writer.drain()
                    return
                if op == 9:
                    writer.write(frame(10, data))
                elif op == 1:
                    writer.write(frame(1, b"echo:" + data))
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, OSError):
            pass
        finally:
            task.cancel()
            self.hmr_open -= 1
            try:
                writer.close()
            except Exception:
                pass


# ====================================================================== 中继

class Relay:
    def __init__(self, authority: RedisPairingAuthority, limits: Limits) -> None:
        self.port = free_port()
        self.app = create_app(authority=authority, limits=limits)
        self.hub = self.app.state.port_relay_hub
        cfg = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, ws="websockets", log_level="warning",
                             ws_max_size=64 * 1024, ws_ping_interval=20.0, ws_ping_timeout=20.0, lifespan="off")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True, name="relay")
        self.thread.start()
        if not wait_until(lambda: self.server.started, 10):
            raise RuntimeError("relay did not start")
        self.url = f"ws://127.0.0.1:{self.port}{SESSION_PATH}"

    def max_inflight(self) -> int:
        out = 0
        for sess in list(self.hub.sessions.values()):
            for st in list(sess.streams.values()):
                out = max(out, st.inflight_to_importer, st.inflight_to_exporter)
        return out

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(5)


# ====================================================================== headless Core

CORE_BOOT = (
    "import sys, logging; sys.path.insert(0, sys.argv[2]);"
    "logging.basicConfig(level=logging.DEBUG, format='%(asctime)s %(threadName)s %(name)s %(message)s');"
    "from python_core.shared.service import runtime_service as rs;"
    "rs.RuntimeService._start_wsl_keepalive = lambda self: None;"
    "from python_core.shared.service.server import run_server;"
    "run_server('127.0.0.1', int(sys.argv[1]))"
)


class Core:
    def __init__(self, root: Path, name: str, user_id: str, device_id: str, token: str, relay_url: str) -> None:
        self.name = name
        self.home = root / name
        self.user_id = user_id
        self.device_id = device_id
        self.token = token
        self.relay_url = relay_url
        self.port = free_port()
        self.proc: Optional[subprocess.Popen[bytes]] = None
        sd = self.home / ".flops-desktop"
        sd.mkdir(parents=True, exist_ok=True)
        (self.home / "AppData" / "Roaming").mkdir(parents=True, exist_ok=True)
        (self.home / "AppData" / "Local").mkdir(parents=True, exist_ok=True)
        (self.home / "Projects").mkdir(exist_ok=True)
        self.write_session(token)
        (sd / "config.json").write_text(json.dumps({
            "workspace_root": str(self.home / "Projects"), "allow_paths_outside_workspace": False,
            "device_id": device_id, "device_name": f"pf-e2e-{name}", "allowed_commands": ["git"],
        }), encoding="utf-8")

    @property
    def session_dir(self) -> Path:
        return self.home / ".flops-desktop"

    def write_session(self, token: str) -> None:
        dead = free_port()  # 不监听：执行端 WS 连不上，不会碰任何真实服务器
        (self.session_dir / "session.json").write_text(json.dumps({
            "user_id": self.user_id, "access_token": token, "server_base_url": f"http://127.0.0.1:{dead}/",
            "device_id": self.device_id,
        }), encoding="utf-8")

    def env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env.update({
            "USERPROFILE": str(self.home), "HOME": str(self.home),
            "APPDATA": str(self.home / "AppData" / "Roaming"), "LOCALAPPDATA": str(self.home / "AppData" / "Local"),
            "FLOPS_PORTFWD_RELAY_URL": self.relay_url, "FLOPS_RUNTIME_URL": f"http://127.0.0.1:{self.port}",
            "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
            # 改了 USERPROFILE/APPDATA 后 Python 的 user site 会跟着漂走；钉回本机原来的 user base（只读）。
            "PYTHONUSERBASE": site.getuserbase(),
        })
        for k in ("FLOPS_BROWSER_BRIDGE_URL", "FLOPS_BROWSER_BRIDGE_TOKEN", "FLOPS_PORTFWD_DISABLE"):
            env.pop(k, None)
        return env

    def start(self) -> None:
        log = open(self.home / f"core-{int(time.time() * 1000)}.log", "wb")
        self.proc = subprocess.Popen([sys.executable, "-c", CORE_BOOT, str(self.port), str(DESKTOP)],
                                     env=self.env(), stdout=log, stderr=subprocess.STDOUT, cwd=str(self.home))
        self.log_path = Path(log.name)
        if not wait_until(lambda: self.health() is not None, 30, 0.2):
            raise RuntimeError(f"core {self.name} did not start; see {self.log_path}")
        if not wait_until(lambda: "端口转发控制通道：" in self.log(), 10, 0.1):
            raise RuntimeError(f"core {self.name} control channel missing; see {self.log_path}")

    def log(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def health(self) -> Optional[Dict[str, Any]]:
        return self.http("GET", "/health")[1] if self._up() else None

    def _up(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=0.3):
                return True
        except OSError:
            return False

    def http(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Tuple[int, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            data = json.dumps(body).encode() if body is not None else None
            conn.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
            resp = conn.getresponse()
            raw = resp.read()
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw.decode("utf-8", "replace")
        finally:
            conn.close()

    def cli(self, *args: str, timeout: float = 60) -> Tuple[int, Any, str]:
        res = subprocess.run([sys.executable, str(DESKTOP / "python_cli" / "flops_cli.py"), "ports", *args, "--json"],
                             env=self.env(), capture_output=True, timeout=timeout, cwd=str(self.home))
        out = res.stdout.decode("utf-8", "replace").strip()
        try:
            parsed: Any = json.loads(out.splitlines()[-1]) if out else None
        except ValueError:
            parsed = out
        return res.returncode, parsed, res.stderr.decode("utf-8", "replace")

    def control(self, op: str, **kw: Any) -> Any:
        """harness 直接走同一条控制通道取内部统计（stats）——同用户、同推导。"""
        orig = ports_cli.session_dir
        ports_cli.session_dir = lambda: self.session_dir  # type: ignore[assignment]
        try:
            return ports_cli.call(op, **kw)
        finally:
            ports_cli.session_dir = orig  # type: ignore[assignment]

    def stop(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        h = self.health()
        if h:
            try:
                self.http("POST", "/core/runtime/shutdown-verified",
                          {"pid": h.get("pid"), "shutdown_token": h.get("shutdown_token")})
            except OSError:
                pass
        try:
            self.proc.wait(20)
        except subprocess.TimeoutExpired:
            print(f"[harness] core {self.name} pid={self.proc.pid} did not exit; terminating our own child")
            self.proc.terminate()
            self.proc.wait(10)


# ====================================================================== 客户端工具

def http_get(port: int, path: str, timeout: float = 30) -> Tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def ws_connect(port: int, timeout: float = 10) -> websocket.WebSocket:
    url = f"ws://127.0.0.1:{port}/hmr"
    return websocket.create_connection(url, timeout=timeout, suppress_origin=True, socket=_direct(url, timeout))


def _direct(url: str, timeout: float = 10) -> socket.socket:
    """本机若设了 HTTP(S)_PROXY，websocket-client 1.9 连 127.0.0.1 也会走代理；直接递一条回环 socket。"""
    from urllib.parse import urlparse
    u = urlparse(url)
    return socket.create_connection((u.hostname or "127.0.0.1", u.port or 80), timeout=timeout)


def ws_closed_within(ws: websocket.WebSocket, seconds: float) -> Optional[float]:
    """返回从现在起到观察到断开的秒数；超时没断返回 None。"""
    t0 = time.monotonic()
    ws.settimeout(0.2)
    while time.monotonic() - t0 < seconds:
        try:
            op, _ = ws.recv_data(control_frame=True)
            if op == websocket.ABNF.OPCODE_CLOSE:
                return time.monotonic() - t0
        except websocket.WebSocketTimeoutException:
            continue
        except (websocket.WebSocketConnectionClosedException, ConnectionError, OSError):
            return time.monotonic() - t0
    return None


def raw_session(url: str, token: str, device_id: str, origin: Optional[str] = None) -> Tuple[Optional[websocket.WebSocket], Dict[str, Any]]:
    try:
        kwargs: Dict[str, Any] = {"timeout": 10, "socket": _direct(url)}
        if origin:
            kwargs["origin"] = origin
        else:
            kwargs["suppress_origin"] = True
        ws = websocket.create_connection(url, **kwargs)
    except Exception as exc:
        return None, {"type": "connect_failed", "error": type(exc).__name__}
    ws.send(json.dumps({"type": "hello", "v": 1, "access_token": token, "device_id": device_id}))
    try:
        reply = json.loads(ws.recv())
    except Exception as exc:
        return None, {"type": "closed", "error": type(exc).__name__}
    return ws, reply


def paired_raw_session(url: str, token: str, device_id: str) -> Tuple[Optional[websocket.WebSocket], Dict[str, Any]]:
    """Explicitly pair a fresh synthetic key, then authenticate with possession proof."""
    private = Ed25519PrivateKey.generate()
    public = base64.b64encode(private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode("ascii")
    pair = websocket.create_connection(url, timeout=10, suppress_origin=True, socket=_direct(url))
    pair.send(json.dumps({"type": "pair", "v": 1, "access_token": token,
                          "device_id": device_id, "public_key": public}))
    challenge = json.loads(pair.recv())
    pair.send(json.dumps({"type": "pair_proof", "signature": base64.b64encode(
        private.sign(base64.b64decode(challenge["challenge"]))).decode("ascii")}))
    paired = json.loads(pair.recv())
    pair.close()
    if paired.get("type") != "pair_ok":
        return None, paired
    ws = websocket.create_connection(url, timeout=10, suppress_origin=True, socket=_direct(url))
    ws.send(json.dumps({"type": "hello", "v": 1, "access_token": token,
                        "device_id": device_id, "public_key": public}))
    auth = json.loads(ws.recv())
    ws.send(json.dumps({"type": "auth_proof", "signature": base64.b64encode(
        private.sign(base64.b64decode(auth["challenge"]))).decode("ascii")}))
    return ws, json.loads(ws.recv())


def raw_request(ws: websocket.WebSocket, msg: Dict[str, Any]) -> Dict[str, Any]:
    ws.send(json.dumps(msg))
    while True:
        reply = json.loads(ws.recv())
        if reply.get("type") != "pong":
            return reply


# ====================================================================== 场景

def scenario(fn: Callable[..., None]) -> Callable[..., None]:
    def wrapped(*a: Any, **kw: Any) -> None:
        try:
            fn(*a, **kw)
        except Exception as exc:  # 场景内异常记为失败，不中断后面的场景
            import traceback
            traceback.print_exc()
            check(f"{fn.__name__} raised", False, f"{type(exc).__name__}: {exc}")
    wrapped.__name__ = fn.__name__
    return wrapped


@scenario
def s_relay_auth(relay: Relay, acc: Accounts, ids: Dict[str, Any]) -> None:
    url = relay.url
    _, r = raw_session(url, "not-a-token", ids["devA"])
    check("relay: invalid token rejected", r.get("code") == "invalid_token", str(r))
    t_unreg = acc.login("pf_e2e_alice", "dev_unregistered")
    acc.r.srem("local_executors:pf_e2e_alice", "dev_unregistered")
    _, r = raw_session(url, t_unreg, "dev_unregistered")
    check("relay: unregistered device rejected", r.get("code") == "device_not_registered", str(r))
    t_other = acc.login("pf_e2e_alice", "dev_tmp2")
    _, r = raw_session(url, t_other, "dev_tmp2", origin="http://evil.example")
    check("relay: browser Origin handshake refused", r.get("type") in ("connect_failed", "closed"), str(r))


@scenario
def s_export_policy(a: Core, dev: DevServer) -> None:
    rc, out, _ = a.cli("export", str(a.port))
    check("export: Core API port forbidden", rc == 1 and out.get("error") == "forbidden_port", str(out))
    rc, out, _ = a.cli("export", "80")
    check("export: privileged port rejected", rc == 1 and out.get("error") == "bad_port", str(out))
    rc, out, _ = a.cli("export", str(free_port()))
    check("export: nothing listening rejected", rc == 1 and out.get("error") == "not_listening", str(out))
    rc, out, _ = a.cli("export", "9222")
    check("export: CDP default port forbidden", rc == 1 and out.get("error") == "forbidden_port", str(out))
    # 假 CDP 端点（同用户进程，/json/version 自报协议版本）
    cdp_port = free_port()
    srv = socket.socket()
    srv.bind(("127.0.0.1", cdp_port))
    srv.listen(4)

    def cdp() -> None:
        try:
            while True:
                c, _ = srv.accept()
                c.recv(4096)
                body = json.dumps({"Browser": "Chrome/140", "Protocol-Version": "1.3",
                                   "webSocketDebuggerUrl": "ws://127.0.0.1/devtools/browser/x"}).encode()
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
                c.close()
        except OSError:
            pass

    threading.Thread(target=cdp, daemon=True).start()
    rc, out, _ = a.cli("export", str(cdp_port))
    check("export: debugger (CDP) endpoint forbidden", rc == 1 and out.get("error") == "forbidden_port", str(out))
    srv.close()


@scenario
def s_forward(a: Core, b: Core, dev: DevServer, ids: Dict[str, Any], *, normal_only: bool) -> None:
    rc, out, err = a.cli("export", str(dev.port), "--name", "vite")
    if not check("export: dev server port exported", rc == 0 and str(out.get("export", "")).startswith("ex_"),
                 f"{out} {err.strip()}"):
        return
    ids["export"] = out["export"]
    if not normal_only:
        rc, out2, _ = a.cli("export", str(dev.port))
        check("export: duplicate export rejected", rc == 1 and out2.get("error") == "already_exported", str(out2))
    rc, items, _ = b.cli("ls", "--remote")
    check("ls --remote: importer sees export of the same account",
          rc == 0 and any(i["export"] == ids["export"] and i["device_id"] == ids["devA"] for i in items), str(items))
    if not normal_only:
        rc, out, _ = a.cli("import", ids["export"], "--local-port", str(free_port()))
        check("import: self-import rejected", rc == 1 and out.get("error") == "self_import", str(out))
        rc, out, _ = b.cli("import", ids["export"], "--local-port", str(dev.port))
        check("import: conflict with an occupied local port", rc == 1 and out.get("error") == "local_port_in_use", str(out))
    lp = free_port()
    rc, out, err = b.cli("import", ids["export"], "--local-port", str(lp))
    if not check("import: bound to 127.0.0.1", rc == 0 and out.get("local_port") == lp, f"{out} {err.strip()}"):
        return
    ids["local_port"], ids["import"] = lp, out["import"]
    if not normal_only:
        rc, out, _ = b.cli("import", ids["export"], "--local-port", str(lp))
        check("import: second import on same local port conflicts", rc == 1 and out.get("error") == "local_port_in_use", str(out))
    status, body = http_get(lp, "/index.html")
    check("http: GET through forward", status == 200 and body == b"hello from devserver GET /index.html", repr(body[:60]))
    conn = http.client.HTTPConnection("127.0.0.1", lp, timeout=10)
    ok = True
    for i in range(5):
        payload = f"keepalive-{i}".encode() * 100
        conn.request("POST", "/echo", body=payload)
        resp = conn.getresponse()
        ok = ok and resp.read() == payload
    conn.close()
    check("http: keep-alive POST echo x5 on one connection", ok)

    ws = ws_connect(lp)
    pushes = [ws.recv() for _ in range(3)]
    ws.send("ping-from-browser")
    echoed = ""
    for _ in range(20):
        msg = ws.recv()
        if msg.startswith("echo:"):
            echoed = msg
            break
    check("websocket/HMR: server pushes arrive", all(str(p).startswith("hmr:update:") for p in pushes), str(pushes))
    check("websocket/HMR: client→server echo", echoed == "echo:ping-from-browser", echoed)
    ws.close()

    st = a.control("status")
    check("ls: exporter shows export", any(e["export"] == ids["export"] for e in st["exports"]), json.dumps(st)[:200])
    st = b.control("status")
    check("ls: importer shows import (no grant credential exposed)",
          any(i["import"] == ids["import"] for i in st["imports"]) and "gr_" not in json.dumps(st), json.dumps(st)[:200])


@scenario
def s_stream_semantics(a: Core, b: Core, dev: DevServer, ids: Dict[str, Any]) -> None:
    # 1) 客户端发完请求立刻半关，响应仍在途：导出方先正常收尾，导入方必须把队列写完
    lp = ids["local_port"]
    sock = socket.create_connection(("127.0.0.1", lp))
    sock.sendall(b"GET /big?mb=4 HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    sock.shutdown(socket.SHUT_WR)
    sock.settimeout(30)
    buf = bytearray()
    while True:
        try:
            chunk = sock.recv(1 << 20)
        except ConnectionResetError:
            # Some kernels report a reset after the peer has already delivered
            # the complete Content-Length body.  The semantic requirement is
            # lossless drain; validate bytes below instead of treating the
            # post-body close flavour as data loss.
            break
        if not chunk:
            break
        buf += chunk
    sock.close()
    body = bytes(buf).split(b"\r\n\r\n", 1)[-1]
    check("half-close: response fully drained after client half-close",
          len(body) == 4 * 2**20 and hashlib.sha256(body).hexdigest() == big_digest(4), f"got {len(body)} bytes")

    # 2) 服务端先开口（连上就推 banner + 1 MiB 再关）：导出方 open_ok 必须先于任何数据帧
    banner = socket.socket()
    banner.bind(("127.0.0.1", 0))
    banner.listen(8)
    bport = banner.getsockname()[1]
    blob = b"BANNER\n" + BLOCK * 16

    def serve() -> None:
        while True:
            try:
                c, _ = banner.accept()
            except OSError:
                return  # 监听已关
            try:  # 单个连接出错（如导出时的调试端点探测提前断开）不影响后续连接
                c.sendall(blob)
            except OSError:
                pass
            finally:
                c.close()

    threading.Thread(target=serve, daemon=True).start()
    rc, out, _ = a.cli("export", str(bport), "--name", "banner")
    blp = free_port()
    rc2, out2, _ = b.cli("import", str(out.get("export")), "--local-port", str(blp))
    try:
        if not check("server-first service exported + imported", rc == 0 and rc2 == 0, f"{out} {out2}"):
            return
        ok = 0
        for _ in range(5):
            c = socket.create_connection(("127.0.0.1", blp), timeout=10)
            got = bytearray()
            try:
                while True:
                    chunk = c.recv(1 << 20)
                    if not chunk:
                        break
                    got += chunk
            finally:
                c.close()
            ok += bytes(got) == blob
        check("server-first: pushed bytes and close arrive intact (5/5)", ok == 5, f"{ok}/5")
    finally:
        b.cli("revoke", str(blp))
        a.cli("revoke", str(bport))
        banner.close()


@scenario
def s_concurrency(b: Core, dev: DevServer, relay: Relay, ids: Dict[str, Any]) -> None:
    lp = ids["local_port"]
    want = big_digest(2)
    results: List[Optional[str]] = [None] * 24

    def worker(i: int) -> None:
        try:
            status, body = http_get(lp, "/big?mb=2", timeout=120)
            results[i] = hashlib.sha256(body).hexdigest() if status == 200 else f"status {status}"
        except Exception as exc:
            results[i] = f"error {type(exc).__name__}"

    t0 = time.monotonic()
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(results))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(180)
    good = sum(1 for r in results if r == want)
    check("concurrency: 24 parallel 2 MiB downloads intact", good == len(results),
          f"{good}/{len(results)} ok in {time.monotonic() - t0:.1f}s; bad={[r for r in results if r != want][:3]}")

    # 上限：每授权 32 条并发流；第 33 条起被拒，释放后恢复
    held: List[websocket.WebSocket] = []
    refused: List[str] = []
    for _ in range(40):
        time.sleep(0.06)  # 低于中继每会话 32 次/秒的开流限速，单测并发上限本身
        try:
            w = ws_connect(lp, timeout=5)
            w.recv()
            held.append(w)
        except Exception as exc:
            refused.append(type(exc).__name__)
    check("limits: concurrent streams per grant capped at 32", len(held) == 32 and len(refused) == 8,
          f"accepted={len(held)} refused={len(refused)} {sorted(set(refused))}")
    for w in held:
        try:
            w.close()
        except Exception:
            pass
    time.sleep(1.0)
    ok = wait_until(lambda: http_get(lp, "/after-limit")[0] == 200, 5, 0.2)
    check("limits: capacity recovers after streams close", ok)


@scenario
def s_backpressure(a: Core, b: Core, dev: DevServer, relay: Relay, ids: Dict[str, Any]) -> None:
    lp = ids["local_port"]
    mb = 64
    sock = socket.create_connection(("127.0.0.1", lp))
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
    start_sent = dev.big_sent
    sock.sendall(f"GET /big?mb={mb} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    got = 0
    h = hashlib.sha256()
    header = b""
    while b"\r\n\r\n" not in header:
        header += sock.recv(4096)
    head, rest = header.split(b"\r\n\r\n", 1)
    h.update(rest)
    got += len(rest)
    while got < 1024 * 1024:
        chunk = sock.recv(65536)
        h.update(chunk)
        got += len(chunk)
    # 消费方停住：上游应被反压停下，而不是把 64 MiB 全塞进 Core / 中继内存
    max_inflight = 0
    samples: List[int] = []
    for _ in range(40):
        time.sleep(0.1)
        max_inflight = max(max_inflight, relay.max_inflight())
        samples.append(dev.big_sent - start_sent)
    stalled = samples[-1] - samples[19]
    sent_while_paused = samples[-1]
    stats_a = a.control("stats")
    stats_b = b.control("stats")
    q_a = max((s["max_queued"] for s in stats_a), default=0)
    q_b = max((s["max_queued"] for s in stats_b), default=0)
    window = max([s["window"] for s in stats_a + stats_b] or [256 * 1024])
    check("backpressure: producer stalls while consumer paused",
          stalled == 0 and sent_while_paused < mb * 1024 * 1024 // 2,
          f"devserver wrote {sent_while_paused / 2**20:.1f} MiB of {mb} while paused; last 2s growth={stalled}")
    check("backpressure: relay in-flight per stream ≤ window", 0 < max_inflight <= window,
          f"max inflight={max_inflight} window={window}")
    check("backpressure: Core queues per stream ≤ window", q_a <= window and q_b <= window,
          f"exporter max_queued={q_a} importer max_queued={q_b}")
    sock.settimeout(60)
    while got < mb * 1024 * 1024:
        chunk = sock.recv(1 << 20)
        if not chunk:
            break
        h.update(chunk)
        got += len(chunk)
    sock.close()
    check("backpressure: resumed transfer completes intact", got == mb * 1024 * 1024 and h.hexdigest() == big_digest(mb),
          f"got {got} bytes")


@scenario
def s_revoke_export(a: Core, b: Core, dev: DevServer, ids: Dict[str, Any]) -> None:
    lp = ids["local_port"]
    ws = ws_connect(lp)
    ws.recv()
    rc, out, _ = a.cli("revoke", ids["export"])
    t_cli_done = time.monotonic()
    dt = ws_closed_within(ws, 5)
    check("revoke(export): command ok", rc == 0 and out.get("revoked") == "export", str(out))
    check("revoke(export): live WebSocket on importer cut immediately", dt is not None and dt < 1.0,
          f"closed {dt if dt is None else round(dt, 3)}s after revoke returned")
    refused = wait_until(lambda: not _connect_ok(lp), 2)
    check("revoke(export): importer listener closed", refused)
    st = b.control("status")
    check("revoke(export): import removed on importer", not st["imports"], json.dumps(st)[:200])
    _ = t_cli_done


def _connect_ok(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


@scenario
def s_revoke_import(a: Core, b: Core, dev: DevServer, ids: Dict[str, Any]) -> None:
    rc, out, _ = a.cli("export", str(dev.port))
    ids["export"] = out.get("export")
    lp = free_port()
    rc, out, _ = b.cli("import", ids["export"], "--local-port", str(lp))
    if not check("re-export + re-import", rc == 0, str(out)):
        return
    ids["local_port"] = lp
    ws = ws_connect(lp)
    ws.recv()
    rc, out, _ = b.cli("revoke", out["import"])
    dt = ws_closed_within(ws, 5)
    check("revoke(import): live WebSocket cut immediately", rc == 0 and dt is not None and dt < 1.0,
          f"rc={rc} closed after {dt}")
    ok = wait_until(lambda: all(e["streams"] == 0 for e in a.control("status")["exports"]), 2)
    check("revoke(import): exporter-side streams released", ok)
    check("revoke(import): listener closed", wait_until(lambda: not _connect_ok(lp), 2))


@scenario
def s_token_revocation(a: Core, b: Core, acc: Accounts, dev: DevServer, ids: Dict[str, Any]) -> None:
    lp = free_port()
    rc, out, _ = b.cli("import", ids["export"], "--local-port", str(lp))
    if not check("import before token revocation", rc == 0, str(out)):
        return
    ws = ws_connect(lp)
    ws.recv()
    acc.logout("pf_e2e_alice", ids["tokB"])  # 服务端登出 = 撤销设备认证
    dt = ws_closed_within(ws, 6)
    check("device auth revoked (logout): live stream cut by relay revalidation", dt is not None and dt < 3.0,
          f"closed after {dt}")
    st = b.control("status")
    check("device auth revoked: importer torn down", not st["imports"] and not st["connected"],
          f"last_error={st.get('last_error')}")
    rc, out, _ = b.cli("import", ids["export"], "--local-port", str(free_port()))
    check("device auth revoked: reconnect refused", rc == 1 and out.get("error") == "invalid_token", str(out))
    # 重新登录（新 token）后恢复：绑定随旧 token 失效而作废
    new_tok = acc.login("pf_e2e_alice", ids["devB"])
    ids["tokB"] = new_tok
    b.write_session(new_tok)
    lp = free_port()
    rc, out, _ = b.cli("import", ids["export"], "--local-port", str(lp))
    check("re-login with a new token re-binds the device", rc == 0, str(out))
    ids["local_port"] = lp


@scenario
def s_local_logout(b: Core, ids: Dict[str, Any]) -> None:
    lp = ids["local_port"]
    ws = ws_connect(lp)
    ws.recv()
    (b.session_dir / "session.json").unlink()
    dt = ws_closed_within(ws, 10)
    check("local logout: forwards torn down without waiting for relay", dt is not None and dt < 7.0, f"after {dt}")
    b.write_session(ids["tokB"])
    lp = free_port()
    rc, out, _ = b.cli("import", ids["export"], "--local-port", str(lp))
    check("local re-login: import works again", rc == 0, str(out))
    ids["local_port"] = lp


@scenario
def s_grant_isolation(relay: Relay, acc: Accounts, ids: Dict[str, Any]) -> None:
    url = relay.url
    tc = acc.login("pf_e2e_alice", "dev_C")
    td = acc.login("pf_e2e_alice", "dev_D")
    tm = acc.login("pf_e2e_mallory", "dev_M")
    wc, r = paired_raw_session(url, tc, "dev_C")
    wd, r2 = paired_raw_session(url, td, "dev_D")
    wm, r3 = paired_raw_session(url, tm, "dev_M")
    if not check("raw sessions for grant isolation", wc and wd and wm and r.get("type") == r2.get("type") == r3.get("type") == "hello_ok",
                 f"{r} {r2} {r3}"):
        return
    assert wc and wd and wm
    rep = raw_request(wm, {"type": "list", "req": 1})
    check("cross-account: list shows nothing of other accounts",
          rep.get("type") == "list_ok" and all(e["device_id"] == "dev_M" for e in rep["exports"]), str(rep))
    rep = raw_request(wm, {"type": "import", "req": 2, "export": ids["export"]})
    check("cross-account: import of another account's export → not_found", rep.get("code") == "not_found", str(rep))
    rep = raw_request(wc, {"type": "import", "req": 3, "export": ids["export"]})
    grant = rep.get("grant")
    check("same account device C obtains a grant", bool(grant), str(rep))
    wd.send(json.dumps({"type": "open", "stream": 1, "grant": grant}))
    rep = json.loads(wd.recv())
    check("grant bound to importer: stolen grant unusable by device D",
          rep.get("type") == "open_fail" and rep.get("reason") == "grant_invalid", str(rep))
    wm.send(json.dumps({"type": "open", "stream": 1, "grant": grant}))
    rep = json.loads(wm.recv())
    check("grant bound to importer: stolen grant unusable cross-account", rep.get("type") == "open_fail", str(rep))
    # 短时：不续期即过期（中继 TTL 在 harness 里设为 4s）
    t0 = time.monotonic()
    wc.settimeout(10)
    got: Dict[str, Any] = {}
    while time.monotonic() - t0 < 10:
        m = json.loads(wc.recv())
        if m.get("type") == "revoked":
            got = m
            break
        wc.send(json.dumps({"type": "ping"}))
    check("grant short-lived: expires without renew", got.get("reason") == "expired" and got.get("grant") == grant,
          f"{got} after {time.monotonic() - t0:.1f}s")
    for w in (wc, wd, wm):
        w.close()


@scenario
def s_exporter_offline_and_restart(a: Core, b: Core, dev: DevServer, ids: Dict[str, Any]) -> None:
    lp = ids["local_port"]
    ws = ws_connect(lp)
    ws.recv()
    a.stop()
    dt = ws_closed_within(ws, 8)
    check("exporter offline (Core stopped): importer stream cut", dt is not None and dt < 5.0, f"after {dt}")
    ok = wait_until(lambda: not b.control("status")["imports"], 5)
    check("exporter offline: import torn down on importer", ok)
    a.start()
    st = a.control("status")
    check("restart: Core does not restore exports", not st["exports"] and not st["connected"], json.dumps(st)[:200])
    rc, items, _ = b.cli("ls", "--remote")
    check("restart: relay no longer lists the old export", rc == 0 and all(i["export"] != ids["export"] for i in items),
          str(items))


@scenario
def s_http_api_untouched(a: Core) -> None:
    probes = [("GET", "/core/ports"), ("POST", "/core/ports/export"), ("GET", "/core/portfwd/status"),
              ("POST", "/core/portfwd/export")]
    codes = []
    for method, path in probes:
        code, _ = a.http(method, path, {"port": 1} if method == "POST" else None)
        codes.append(code)
    check("Core HTTP API exposes no port-forward operations", all(c == 404 for c in codes), str(codes))


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--normal-only", action="store_true", help="only run the isolated export/import success path")
    args = ap.parse_args()
    with TestSandbox() as sandbox, redis.Redis(unix_socket_path=sandbox.socket, db=7) as r:
        return run_harness(args, sandbox.root.parent, r)


def run_harness(args: argparse.Namespace, temp_parent: Path, r: "redis.Redis[bytes]") -> int:
    root = Path(tempfile.mkdtemp(prefix="flops-portfwd-e2e-", dir=temp_parent))
    print(f"[harness] temp root {root}")
    import logging
    relay_log = logging.getLogger("flops.port_relay")
    relay_log.setLevel(logging.INFO)
    relay_log.addHandler(logging.FileHandler(root / "relay.log", encoding="utf-8"))
    acc = Accounts(r)
    authority = RedisPairingAuthority(r)
    relay = Relay(authority, Limits(grant_ttl_s=4.0, revalidate_interval_s=1.0))
    dev = DevServer()
    ids: Dict[str, Any] = {"devA": "dev_pfe2e_A", "devB": "dev_pfe2e_B"}
    ids["tokA"] = acc.login("pf_e2e_alice", ids["devA"])
    ids["tokB"] = acc.login("pf_e2e_alice", ids["devB"])
    a = Core(root, "coreA", "pf_e2e_alice", ids["devA"], ids["tokA"], relay.url)
    b = Core(root, "coreB", "pf_e2e_alice", ids["devB"], ids["tokB"], relay.url)
    cores = [a, b]
    try:
        a.start()
        b.start()
        print(f"[harness] relay={relay.url} dev=127.0.0.1:{dev.port} coreA=:{a.port} pid={a.proc and a.proc.pid} "
              f"coreB=:{b.port} pid={b.proc and b.proc.pid}")
        for core in cores:
            rc, out, err = core.cli("pair")
            check(f"pair: {core.name} explicit one-shot enrollment",
                  rc == 0 and len(str(out.get("key_id", ""))) == 64, f"{out} {err.strip()}")
        if not args.normal_only:
            s_http_api_untouched(a)
            s_export_policy(a, dev)
        s_forward(a, b, dev, ids, normal_only=args.normal_only)
        if not args.normal_only:
            s_relay_auth(relay, acc, ids)
        if not args.normal_only and "local_port" in ids:
            s_stream_semantics(a, b, dev, ids)
            s_concurrency(b, dev, relay, ids)
            s_backpressure(a, b, dev, relay, ids)
            s_revoke_export(a, b, dev, ids)
            s_revoke_import(a, b, dev, ids)
            s_token_revocation(a, b, acc, dev, ids)
            s_local_logout(b, ids)
            s_grant_isolation(relay, acc, ids)
            s_exporter_offline_and_restart(a, b, dev, ids)
        rc, out, err = b.cli("unpair")
        check("unpair: proven device credential revoked", rc == 0 and out.get("revoked") is True,
              f"{out} {err.strip()}")
        rc, out, _ = b.cli("ls", "--remote")
        check("unpair: later relay authentication is default-denied",
              rc == 1 and out.get("error") == "device_not_paired", str(out))
    finally:
        for c in cores:
            try:
                c.stop()
            except Exception as exc:
                print(f"[harness] stop {c.name}: {exc}")
        relay.stop()
        if not args.keep:
            shutil.rmtree(root, ignore_errors=True)
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n[harness] {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    for name, _, detail in failed:
        print(f"  FAIL {name}: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

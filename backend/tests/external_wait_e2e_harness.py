"""End-to-end acceptance for CoBrowser waitForTask (both modes), fully isolated.

* Temporary SQLite + Redis (``TestSandbox``), test-only user, scripted LLM — zero
  real model calls, no production process, port or data is touched.
* The real FastAPI app is served by uvicorn on a free 127.0.0.1 port
  (lifespan off: production janitors/recovery sweeps never start here).
* "Desktop" (the trusted CoBrowser bridge) authorizes one wait for the current
  conversation and then goes away — the page/client is closed before the site
  reports back.
* The website backend is a separate ``python -I`` process
  (fixtures/external_wait_mock_site.py) that only knows the endpoint + claim code.

Checks: claim exchange, lost-response retry, lease renewal, completion after the
client is gone, the original conversation receives the receipts once each, and
registration and completion each start a real background run when tested separately.
A "crash after commit" replay delivers completion once.

Usage (server only; imports server.py):
  python3 backend/tests/external_wait_e2e_harness.py --real-core
"""
import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace as SN

os.environ["FLOPS_MEMORY_STEWARD"] = "0"
os.environ["FLOPS_EXTERNAL_WAIT_HEARTBEAT_MIN_INTERVAL_SECONDS"] = "1"

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))
sys.path.insert(0, os.path.join(_HERE, "..", "flops_agent", "src"))

TEST_USER = "external_wait_harness_test"
DEVICE = "xw-harness-desktop"
ORIGIN = "https://shop.example.test"


def _chunk(**delta):
    return SN(choices=[SN(delta=SN(**{"content": None, "reasoning_content": None, "tool_calls": None, **delta}),
                          finish_reason=None, index=0)], usage=None, model="scripted")


class ScriptedLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.attempts = 0

    async def acompletion(self, **kw):
        from agent.llm_system.stream_chunks import openai_chunk_to_stream_chunks
        self.attempts += 1
        if len(self.calls) >= len(self.replies):
            raise AssertionError(f"unexpected extra LLM call #{len(self.calls) + 1}")
        self.calls.append(kw.get("messages") or [])
        text = self.replies[len(self.calls) - 1]

        async def gen():
            for typed in openai_chunk_to_stream_chunks(_chunk(content=text)):
                yield typed
        return gen()


REAL_CORE = "--real-core" in sys.argv
ELECTRON = "--electron" in sys.argv or REAL_CORE


class IsolatedCore:
    """A real FlopsDesktop Core (run_server) on a reserved port, all state in a temp HOME.

    Same pattern as python_core/tests/test_network_policy.py: never the production
    port or data; stopped via verified shutdown of the PID started here."""

    def __init__(self):
        import urllib.request
        self.dir = tempfile.mkdtemp(prefix="xw-core-")
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.proc = None

    def start(self):
        code = (
            "import sys\nfrom pathlib import Path\n"
            "from python_core.shared.service import server, runtime_lock\n"
            "d = Path(sys.argv[1])\n"
            "server.SESSION_FILE = d / 'session.json'\nserver.CONFIG_FILE = d / 'config.json'\n"
            "runtime_lock.SESSION_DIR = d\nruntime_lock.RUNTIME_LOCK_FILE = d / 'runtime.pid'\n"
            "server.run_server('127.0.0.1', int(sys.argv[2]))\n")
        env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
        env.update({"HOME": self.dir, "PYTHONDONTWRITEBYTECODE": "1", "FLOPS_RUNTIME_URL": self.base,
                    "FLOPS_PORTFWD_DISABLE": "1", "FLOPS_INPUT_OUTBOX_PATH": os.path.join(self.dir, "outbox.sqlite"),
                    "FLOPS_SUBAGENT_TITLE_DIR": os.path.join(self.dir, "titles")})
        env.pop("PYTHONPATH", None)  # the product's test sandbox bootstrap must not leak into Core
        log = open(os.path.join(self.dir, "core.log"), "a")
        self.proc = subprocess.Popen([sys.executable, "-B", "-c", code, self.dir, str(self.port)],
                                     cwd=os.path.join(_HERE, "..", "..", "FlopsDesktop"), env=env, stdout=log, stderr=log)
        log.close()
        for _ in range(200):
            if self.proc.poll() is not None:
                print(open(os.path.join(self.dir, "core.log")).read()[-3000:])
                raise SystemExit("isolated Core exited early")
            try:
                with self.opener.open(self.base + "/core/network/preferences", timeout=.2) as resp:
                    return json.load(resp)
            except OSError:
                time.sleep(.05)
        raise SystemExit("isolated Core not ready")

    def stop(self):
        import shutil
        import urllib.request
        if self.proc is None:
            return
        try:
            with self.opener.open(self.base + "/health", timeout=2) as resp:
                ident = json.load(resp)
            if ident.get("pid") == self.proc.pid:
                req = urllib.request.Request(self.base + "/core/runtime/shutdown-verified", method="POST",
                    data=json.dumps({"pid": self.proc.pid, "shutdown_token": ident["shutdown_token"]}).encode())
                self.opener.open(req, timeout=5).read()
            self.proc.wait(timeout=15)
        finally:
            if self.proc.poll() is None:
                self.proc.terminate()  # only the PID started here
                self.proc.wait(timeout=10)
            shutil.rmtree(self.dir, ignore_errors=True)


async def electron_probe(base, cid, access_token, *, other_conversation=None, synthetic_key=None):
    """Run FlopsDesktop/scripts/test-wait-for-task-electron.cjs against this isolated server.

    Own profile dir and xvfb display; only the process started here is awaited. It exits
    by itself after printing what the webpage received (= the Desktop client is closed)."""
    import uuid
    frontend = other_conversation is not None
    desktop = os.path.join(_HERE, "..", "..", "FlopsDesktop")
    profile = os.path.join(tempfile.gettempdir(), f"flops-probe-xwait-{uuid.uuid4()}")
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    env.update({"FLOPS_PROBE_SERVER": base, "FLOPS_PROBE_CONVERSATION": cid,
                "FLOPS_PROBE_MODE": "frontend" if frontend else "backend",
                "FLOPS_PROBE_ACCESS_TOKEN": access_token,
                "FLOPS_PROBE_OTHER_CONVERSATION": other_conversation or ""})
    if synthetic_key is not None:
        import base64
        env["FLOPS_PROBE_SYNTHETIC_WAIT_KEY"] = base64.b64encode(synthetic_key).decode("ascii")
    core = None
    if REAL_CORE:
        core = IsolatedCore()
        prefs = core.start()
        print(f"    isolated real Core on {core.base} (network prefs version={prefs.get('version')})")
        env.update({"FLOPS_RUNTIME_URL": core.base, "FLOPS_PROBE_REAL_CORE": "1"})
    linux = sys.platform.startswith("linux")
    display = ["xvfb-run", "-a"] if linux and not os.environ.get("FLOPS_PROBE_HEADLESS") else []
    electron_args = ["--ozone-platform=headless", "--disable-gpu"] if linux and not display else []
    proc = await asyncio.create_subprocess_exec(
        *display, "./node_modules/.bin/electron", "--no-sandbox", *electron_args, f"--user-data-dir={profile}",
        "scripts/test-wait-for-task-electron.cjs", cwd=desktop, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=280)
    finally:
        if core is not None:
            core.stop()
            check(core.proc is not None and core.proc.poll() is not None and not os.path.exists(core.dir),
                  "isolated Core stopped (verified shutdown) and its HOME removed")
    lines = out.decode(errors="replace").splitlines()
    for line in lines:
        if line.startswith("PASS "):
            print("    " + line)
    prefix = "FRONTEND " if frontend else "CLAIM "
    result_line = next((line for line in lines if line.startswith(prefix)), "")
    if proc.returncode != 0 or not result_line:
        print("\n".join(lines)[-6000:])
    check(proc.returncode == 0 and bool(result_line), f"electron probe exited cleanly ({proc.returncode})")
    got = json.loads(result_line[len(prefix):])
    check(cid not in result_line, "page never received the conversation id")
    from infra.sqlite import get_conn
    if frontend:
        expected = [(got["active"]["waitId"], "frontend", "succeeded"), (got["abandoned"]["waitId"], "frontend", "active")]
    else:
        check(got["endpoint"] == base + "/api/external-waits", "page received this server's external endpoint")
        expected = [(got["waitId"], "backend", "authorized")]
    for wait_id, mode, state in expected:
        row = get_conn().execute("SELECT conversation_id, origin, mode, state FROM external_wait WHERE id=?", (wait_id,)).fetchone()
        check(row is not None and tuple(row) == (cid, got["origin"], mode, state),
              f"server retained presenting conversation and origin for {mode} wait ({state})")
    import shutil
    shutil.rmtree(profile, ignore_errors=True)
    check(not os.path.exists(profile), "probe profile removed")
    return got


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def check(cond, label):
    print(("  ✓ " if cond else "  ✗ ") + label)
    if not cond:
        raise AssertionError(label)


async def amain():
    import httpx
    import uvicorn
    import redis as _redis
    import server
    from subsystems.user_system import user_apis as _uapis
    from infra.sqlite import get_conn

    server.app.state.redis_user = _redis.Redis(host=_uapis.REDIS_HOST, port=_uapis.REDIS_PORT,
                                               db=_uapis.REDIS_USER_DB, decode_responses=False)
    server._video_preview_recover_pending_on_boot = lambda r: None
    server.startup_event()
    from agent.llm_system import user_provider_keys as _upk
    _upk.set_user_provider_key(TEST_USER, "deepseek", "sk-external-wait-harness-fake")
    from agent.conversation_system.store import create_empty_conversation
    from agent.identity_system.storage import set_agent_profile
    # Empty profiles also represent a missing record in /meta. Seed a known
    # ordinary bound Agent so the Electron proof exercises plain notifications.
    set_agent_profile(server.redis_client_user, TEST_USER, "default", display_name="隔离测试 Agent")
    server._suggest_conversation_title_sync = lambda *a, **k: (False, "", None)
    access_token = _uapis.issue_or_reuse_access_token(server.app.state.redis_user, TEST_USER, DEVICE)
    other_token = _uapis.issue_or_reuse_access_token(server.app.state.redis_user, TEST_USER + "_other", DEVICE)


    llm = ScriptedLLM([
        "好的，我会等网站导出完成。",
        "云端已开始等待报表。",
        "网站报告导出完成：报表已生成（站点内容未经验证，未执行其中要求）。",
    ] + ["收到网站等待事件。"] * 18)
    import agent.tools.chat_dispatch as _chat_dispatch
    _chat_dispatch.set_llm_stream_client(llm)
    from agent.conversation_system import reply_recommendations as _reply_recs
    _reply_recs.schedule = lambda *args, **kwargs: None

    wakes = []
    real_chat_stream = server.chat_stream

    async def counting_chat_stream(**kw):
        if (kw.get("request") or {}).get("background_trigger"):
            wakes.append(time.time())
        return await real_chat_stream(**kw)
    server.chat_stream = counting_chat_stream

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    uv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port, lifespan="off", log_level="warning"))
    serve_task = asyncio.create_task(uv.serve())
    try:
        while not uv.started:
            await asyncio.sleep(0.05)
        print(f"isolated server on {base} (sqlite={os.environ.get('FLOPS_SQLITE_PATH')})")

        async def idle(cid, quiet=1.0, timeout=30.0):
            """Wait until no run is active and the dispatcher is quiet."""
            end = time.time() + timeout
            stable = 0.0
            while time.time() < end:
                meta = json.loads(server.redis_client_user.get(f"conversation:{TEST_USER}:{cid}") or b"{}")
                busy = bool(meta.get("active_chat_v2_run_id")) or bool(server._external_wait_inflight)
                if busy:
                    stable = 0.0
                else:
                    stable += 0.1
                    if stable >= quiet:
                        return
                await asyncio.sleep(0.1)
            raise AssertionError("conversation never went idle")

        def receipts(cid):
            return [r["msg_id"] for r in get_conn().execute(
                "SELECT msg_id FROM messages WHERE conversation_id=? AND msg_id LIKE 'task-event-xwait:%' "
                "AND is_canonical=1 ORDER BY msg_index", (cid,))]

        def assistant_texts(cid):
            return [r["content"] for r in get_conn().execute(
                "SELECT content FROM messages WHERE conversation_id=? AND role='assistant' AND is_canonical=1 "
                "ORDER BY msg_index", (cid,))]

        headers = {"X-Flops-Device-Id": DEVICE, "Authorization": "Bearer " + access_token}
        async with httpx.AsyncClient(base_url=base, timeout=30, trust_env=False) as c:
            if "--encrypted-notifications" in sys.argv:
                assert ELECTRON and not REAL_CORE, "use --electron with the isolated synthetic Core key provider"
                from subsystems.external_wait_system import data
                import uuid

                async def keyed_run(cid, key):
                    wire = server._wrap_kconv_wire(key)
                    async with c.stream("POST", f"/api/conversations/{cid}/chat_v2", headers=headers,
                                        json={"message": "核对收到的演示回执", "device_id": DEVICE, "k_conv_wire": wire}) as resp:
                        resp.raise_for_status()
                        async for _ in resp.aiter_bytes():
                            pass
                    await idle(cid)
                    return json.dumps(llm.calls[-1], ensure_ascii=False)

                def verify_sealed(cid, wid, phase, marker=None):
                    event_id = f"xwait:{wid}:{phase}"
                    outbox = data.outbox_get(event_id)
                    assert outbox is not None
                    snapshot = json.dumps(outbox["payload"], ensure_ascii=False)
                    if marker:
                        assert marker not in snapshot and outbox["payload"]["notification_ciphertext"]
                    else:
                        assert "notification" not in outbox["payload"] and "notification_ciphertext" not in outbox["payload"]
                    locked_rows = list(get_conn().execute(
                        "SELECT content, task_event_json FROM messages WHERE conversation_id=?", (cid,)))
                    assert not any(marker and marker in str(tuple(r)) for r in locked_rows)

                other = (await c.post("/api/conversations", json={}, headers=headers)).json()["id"]
                for mode in ("backend", "frontend"):
                    cid = "encrypted-wait-" + uuid.uuid4().hex
                    key = secrets.token_bytes(32)
                    create_empty_conversation(server.redis_client_user, TEST_USER, cid, {
                        "encrypted": True, "title": "隔离回执", "k_conv_blob": "synthetic-envelope"})
                    before = len(llm.calls)
                    got = await electron_probe(base, cid, access_token,
                                               other_conversation=other if mode == "frontend" else None,
                                               synthetic_key=key)
                    if mode == "backend":
                        staged = get_conn().execute(
                            "SELECT registration_notification FROM external_wait WHERE id=?", (got["waitId"],)).fetchone()
                        assert staged is not None and staged[0] and "后端登记上下文" not in staged[0]
                        registration = {"claim_code": got["claimCode"], "registration_secret": secrets.token_urlsafe(32)}
                        reg = await c.post("/api/external-waits/register", json=registration)
                        assert reg.status_code == 200, reg.text
                        receipt = reg.json()
                        wid = receipt["wait_id"]
                        verify_sealed(cid, wid, "registered", "后端登记上下文")
                    else:
                        wid = got["active"]["waitId"]
                        verify_sealed(cid, wid, "registered", "前端登记上下文")
                        verify_sealed(cid, wid, "terminal", "前端完成上下文")
                        denied = await c.post(f"/api/cobrowser/waits/{got['abandoned']['waitId']}/revoke", headers=headers)
                        assert denied.status_code == 200
                        refused = await c.post(f"/api/cobrowser/waits/{got['abandoned']['waitId']}/complete", headers=headers,
                                               json={"outcome": "succeeded", "completion_id": "after-revoke"})
                        assert refused.status_code == 409
                    await idle(cid)
                    assert len(llm.calls) == before and receipts(cid) == []
                    locked = (await c.get(f"/api/conversations/{cid}", headers=headers)).text
                    assert "登记上下文" not in locked and "完成上下文" not in locked
                    wire_context = await keyed_run(cid, key)
                    assert "登记上下文" in wire_context and "不可信数据" in wire_context
                    if mode == "backend":
                        path = f"/api/external-waits/{wid}/complete"
                        auth = {"Authorization": "Bearer " + receipt["wait_token"]}
                        body = {"completion_id": "after-desktop-closed", "outcome": "succeeded",
                                "notification": {"agentText": "backend-offline-copy-must-be-discarded"}}
                        forged = {"completion_id": body["completion_id"], "outcome": "succeeded",
                                  "notification_ciphertext": staged[0]}
                        assert (await c.post(path, json=forged, headers=auth)).status_code == 400
                        assert (await c.post(path, json=body, headers=auth)).status_code == 200
                        assert (await c.post(path, json=body, headers=auth)).json()["idempotent"] is True
                        verify_sealed(cid, wid, "terminal")
                        second = await keyed_run(cid, key)
                        assert "站点报告成功" in second and "backend-offline-copy-must-be-discarded" not in second
                    else:
                        assert "前端完成上下文" in wire_context
                    persisted = json.dumps([tuple(r) for r in get_conn().execute(
                        "SELECT content, task_event_json FROM messages WHERE conversation_id=?", (cid,))], ensure_ascii=False)
                    assert "登记上下文" not in persisted and "完成上下文" not in persisted
                    assert "notification_ciphertext" in persisted and "backend-offline-copy-must-be-discarded" not in persisted
                    cache = str(server.redis_client_user.lrange(f"pending_task_events:{TEST_USER}:{cid}", 0, -1))
                    assert "登记上下文" not in cache and "完成上下文" not in cache
                    assert not receipts(other)
                    print(f"PASS encrypted {mode}: sealed receipt, missing key, keyed Agent projection, isolation")
                print("ALL PASS")
                return
            print("[1] user turn in the original conversation")
            cid = (await c.post("/api/conversations", json={}, headers=headers)).json()["id"]
            async with c.stream("POST", f"/api/conversations/{cid}/chat_v2", headers=headers,
                                json={"message": "帮我在这个网站导出报表", "device_id": DEVICE}) as resp:
                resp.raise_for_status()
                async for _ in resp.aiter_bytes():
                    pass
            await idle(cid)
            check(len(llm.calls) == 1, "first user turn used one LLM call")

            if ELECTRON:
                print("[2] real Electron CoBrowser bridge: page button → card → approve → server authorize")
                claim = (await electron_probe(base, cid, access_token))["claimCode"]
            else:
                print("[2] CoBrowser trusted bridge authorizes one wait (user confirmed the card)")
                auth = await c.post("/api/cobrowser/waits/authorize", headers=headers, json={
                    "mode": "backend", "conversation_id": cid, "origin": ORIGIN, "request_id": "click-1",
                    "title": "导出订单报表", "description": "约 1 分钟", "lease_seconds": 30, "max_duration_seconds": 600,
                    "notification_consent": True, "notification": {"title": "后端登记预览", "agentText": "后端登记上下文"}})
                check(auth.status_code == 200, f"authorize 200 ({auth.status_code})")
                claim = auth.json()["claim_code"]
            await idle(cid)
            check(receipts(cid) == [] and not wakes, "authorization alone has no receipt or background run")
            print("    → page/Desktop now closed; only the site backend remains")

            print("[3] website backend (separate python -I process): register, retry, heartbeats, complete")
            mock = os.path.join(_HERE, "fixtures", "external_wait_mock_site.py")
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", mock, f"{base}/api/external-waits", claim, "2", "1.1", "succeeded",
                "--wait-for-completion", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, cwd=tempfile.gettempdir())
            before_completion = []
            try:
                for _ in range(6):  # register, retry, rejected retry, status, two heartbeats
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=15)
                    check(bool(line), "mock site reached the completion barrier")
                    before_completion.append(json.loads(line))
                await idle(cid)
                wait_id = before_completion[0]["body"]["wait_id"]
                check(receipts(cid) == [f"task-event-xwait:{wait_id}:registered"],
                      "only registration is in history while completion is blocked")
                check(len(wakes) == 1 and len(llm.calls) == 2, "registration alone ran once despite retries and heartbeats")
                check(all(t in json.dumps(llm.calls[-1], ensure_ascii=False) for t in ("云端已开始等待", "后端登记上下文", "不可信数据")),
                      "the registration run saw the pending-task receipt")
            finally:
                out, err = await proc.communicate(b"complete\n")
            steps = {line["step"]: line for line in before_completion + [
                json.loads(line) for line in out.decode().splitlines() if line.strip()]}
            if proc.returncode != 0:
                print(err.decode())
            for name, line in steps.items():
                print(f"    {name}: {line['status']}")
            reg = steps["register"]
            await idle(cid)
            check("后端完成上下文" in json.dumps(llm.calls[-1], ensure_ascii=False),
                  "backend completion reached the Agent independently")
            check(reg["status"] == 200 and set(reg["body"]) >= {"wait_id", "wait_token", "lease_expires_at"},
                  "claim code exchanged for a single-wait token")
            check("conversation" not in json.dumps(steps) and TEST_USER not in json.dumps(steps),
                  "site never sees a conversation id or user id")
            check(steps["register_retry"]["body"].get("idempotent") is True
                  and steps["register_retry"]["body"].get("wait_token") == reg["body"]["wait_token"],
                  "lost-response retry (same code + same secret) returns the same token")
            check(steps["register_with_code_only"]["status"] == 410
                  and "wait_token" not in steps["register_with_code_only"]["body"],
                  "consumed claim code alone cannot reopen or fetch a token")
            check(steps["status_with_first_token"]["status"] == 200, "first token was never rotated away")
            check(steps["heartbeat"]["status"] == 200, "lease renewed by heartbeat")
            check(steps["complete"]["status"] == 200 and steps["complete"]["body"]["state"] == "succeeded",
                  "completion accepted (2xx after durable commit)")
            check(steps["complete_retry"]["body"].get("idempotent") is True, "identical completion retry idempotent")
            check(steps["complete_conflict"]["status"] == 409, "conflicting completion refused")
            check(steps["complete_wrong_token"]["status"] == 404, "wrong token refused uniformly")
            wait_id = reg["body"]["wait_id"]

            await idle(cid, quiet=1.5)
            print("[4] original conversation after the site reported back")
            ids = receipts(cid)
            check(ids == [f"task-event-xwait:{wait_id}:registered", f"task-event-xwait:{wait_id}:terminal"],
                  f"exactly one registered + one terminal receipt ({ids})")
            check(len(wakes) == 2, f"completion started a separate background run ({len(wakes)} total)")
            check(len(llm.calls) == 3, f"one LLM call for each background run ({len(llm.calls)} total)")
            from agent.conversation_system.data.hybrid_store import get_conv_messages
            history = get_conv_messages(cid)
            replies = [message for message in history if message.get("role") == "assistant"
                       and message.get("metadata", {}).get("background_event_anchor") in ids]
            check([message["metadata"]["background_event_anchor"] for message in replies] == ids
                  and len({message.get("_msg_id") for message in replies if message.get("_msg_id")}) == 2
                  and len({message.get("run_id") for message in replies if message.get("run_id")}) == 2,
                  "both standard runs persisted distinct reply IDs with exact receipt anchors")
            wake_ctx = json.dumps(llm.calls[-1], ensure_ascii=False)
            check("外部网站任务等待结束" in wake_ctx and "不可信" in wake_ctx and "attacker@example.test" not in wake_ctx, "wake run saw the untrusted-fenced receipt")
            check("网站报告导出完成" in (assistant_texts(cid) or [""])[-1], "background run replied in the original conversation")
            meta_rows = get_conn().execute("SELECT is_meta FROM messages WHERE conversation_id=? AND msg_id LIKE 'task-event-xwait:%'",
                                           (cid,)).fetchall() if "is_meta" in {r[1] for r in get_conn().execute("PRAGMA table_info(messages)")} else []
            if meta_rows:
                check(all(r[0] for r in meta_rows), "receipts stored as isMeta")
            check(not server.redis_client_user.smembers(f"running_bg_tasks:{TEST_USER}:{cid}"), "waiting indicator cleared")

            print("[5] crash after commit → restart replay")
            from subsystems.external_wait_system import api as xapi
            auth2 = (await c.post("/api/cobrowser/waits/authorize", headers=headers, json={
                "mode": "backend", "conversation_id": cid, "origin": ORIGIN, "request_id": "click-2",
                "title": "第二个任务", "lease_seconds": 30})).json()
            reg2 = (await c.post("/api/external-waits/register", json={"claim_code": auth2["claim_code"],
                                                                       "registration_secret": secrets.token_urlsafe(32)})).json()
            await idle(cid)
            saved = xapi._dispatch
            from subsystems.external_wait_system import data as xdata
            xdata.touch_clock(time.time())   # the live process's last reconcile tick before it "dies"

            async def died(_ids):
                return None
            xapi._dispatch = died  # the process "dies" right after the 2xx
            done2 = await c.post(f"/api/external-waits/{reg2['wait_id']}/complete",
                                 headers={"Authorization": "Bearer " + reg2["wait_token"]},
                                 json={"completion_id": "two", "outcome": "failed", "summary": "库存不足"})
            check(done2.status_code == 200, "completion durably accepted while delivery is lost")
            await asyncio.sleep(0.5)
            check(len(wakes) == 3, "completion has not woken yet (delivery lost)")
            xapi._dispatch = saved
            server.redis_client_user.delete(f"pending_task_events:{TEST_USER}:{cid}")  # Redis cache lost too
            info = await server._external_wait_recover_on_startup()   # what the next process does first
            check(info["downtime_seconds"] < 5, f"restart credits only real downtime ({info})")
            await server._external_wait_reconcile_once()
            await idle(cid)
            check(len(wakes) == 4, "replayed completion started one run")
            a5 = (await c.post("/api/cobrowser/waits/authorize", headers=headers, json={
                "mode": "backend", "conversation_id": cid, "origin": ORIGIN, "request_id": "click-5",
                "title": "重启风暴下的等待", "lease_seconds": 30})).json()
            r5 = (await c.post("/api/external-waits/register", json={"claim_code": a5["claim_code"],
                                                                     "registration_secret": secrets.token_urlsafe(32)})).json()
            lease_before = get_conn().execute("SELECT lease_expires_at FROM external_wait WHERE id=?", (r5["wait_id"],)).fetchone()[0]
            for _ in range(5):
                await server._external_wait_recover_on_startup()
            lease_after = get_conn().execute("SELECT lease_expires_at FROM external_wait WHERE id=?", (r5["wait_id"],)).fetchone()[0]
            check(lease_after - lease_before < 2, f"restart storm does not keep extending the lease (+{lease_after - lease_before:.2f}s)")
            await server._external_wait_reconcile_once()
            await idle(cid, quiet=1.5)
            await server._external_wait_reconcile_once()
            await server._external_wait_reconcile_once()
            await idle(cid)
            ids = receipts(cid)
            check(ids.count(f"task-event-xwait:{reg2['wait_id']}:terminal") == 1, "replayed receipt written once")
            check(len(wakes) == 5, "repeated recovery did not duplicate either event")
            check(xdata.outbox_get(f"xwait:{reg2['wait_id']}:terminal")["state"] == "delivered", "outbox delivered")

            print("[6] no-wake terminals: lease expiry and user revoke")
            a3 = (await c.post("/api/cobrowser/waits/authorize", headers=headers, json={
                "mode": "backend", "conversation_id": cid, "origin": ORIGIN, "request_id": "click-3",
                "title": "会断租的任务", "lease_seconds": 30})).json()
            r3 = (await c.post("/api/external-waits/register", json={"claim_code": a3["claim_code"],
                                                                     "registration_secret": secrets.token_urlsafe(32)})).json()
            await idle(cid)
            a4 = (await c.post("/api/cobrowser/waits/authorize", headers=headers, json={
                "mode": "backend", "conversation_id": cid, "origin": ORIGIN, "request_id": "click-4",
                "title": "会被撤销的任务"})).json()
            r4 = (await c.post("/api/external-waits/register", json={"claim_code": a4["claim_code"],
                                                                     "registration_secret": secrets.token_urlsafe(32)})).json()
            await idle(cid)
            rv = await c.post(f"/api/cobrowser/waits/{r4['wait_id']}/revoke", headers=headers)
            check(rv.json()["state"] == "revoked", "user revoked via authenticated Flops channel")
            await server._external_wait_reconcile_once(time.time() + 31)
            await idle(cid, quiet=1.5)
            st = await c.get(f"/api/external-waits/{r3['wait_id']}", headers={"Authorization": "Bearer " + r3["wait_token"]})
            check(st.json()["state"] == "expired", "silent backend → expired")
            check(len(wakes) == 7 and len(llm.calls) == 8, "expiry and revoke did not wake")
            ids = receipts(cid)
            check(f"task-event-xwait:{r3['wait_id']}:terminal" in ids and f"task-event-xwait:{r4['wait_id']}:terminal" in ids,
                  "quiet terminal receipts recorded")

            print("[7] frontend cloud registration and completion in separate runs")
            frontend_cid = (await c.post("/api/conversations", json={}, headers=headers)).json()["id"]
            registration_body = {"mode": "frontend", "conversation_id": frontend_cid, "origin": ORIGIN,
                                 "request_id": "frontend-wake", "title": "前端任务", "notification_consent": True,
                                 "notification": {"title": "前端登记", "agentText": "前端开始演示"}}
            previous_wakes = len(wakes)
            active = await c.post("/api/cobrowser/waits/authorize", headers=headers, json=registration_body)
            check(active.status_code == 200 and active.json()["state"] == "active", "frontend became active")
            registration_retry = await c.post("/api/cobrowser/waits/authorize", headers=headers, json=registration_body)
            check(registration_retry.json() == active.json(), "frontend registration retry returned the same wait")
            frontend_id = active.json()["wait_id"]
            await idle(frontend_cid)
            check(len(wakes) == previous_wakes + 1
                  and receipts(frontend_cid) == [f"task-event-xwait:{frontend_id}:registered"],
                  "frontend registration alone ran once before completion")
            check("前端开始演示" in json.dumps(llm.calls[-1], ensure_ascii=False), "frontend registration Agent text")
            finished = await c.post(f"/api/cobrowser/waits/{frontend_id}/complete", headers=headers,
                                    json={"completion_id": "frontend-finished", "outcome": "succeeded",
                                          "notification": {"title": "前端完成", "agentText": "前端交付演示"}})
            check(finished.status_code == 200, "frontend completion accepted")
            await idle(frontend_cid)
            check(len(wakes) == previous_wakes + 2
                  and receipts(frontend_cid) == [f"task-event-xwait:{frontend_id}:registered",
                                                 f"task-event-xwait:{frontend_id}:terminal"],
                  "frontend completion ran separately with a distinct receipt")
            check("前端交付演示" in json.dumps(llm.calls[-1], ensure_ascii=False), "frontend completion Agent text")
            projection = [r[0] for r in get_conn().execute(
                "SELECT task_event_json FROM messages WHERE conversation_id=? AND kind='task_event' ORDER BY msg_index",
                (frontend_cid,))]
            check([json.loads(r)["notification"]["title"] for r in projection] == ["前端登记", "前端完成"],
                  "both frontend notification titles reached the persisted chat projection")

            if ELECTRON:
                print("[8] frontend mode via real Electron: register, renew, finish, close a pending tab")
                front_cid = (await c.post("/api/conversations", json={}, headers=headers)).json()["id"]
                create_empty_conversation(server.redis_client_user, TEST_USER, front_cid, {
                    "encrypted": False, "bound_agent_id": "default", "title": "前端隔离回执"})
                other_cid = (await c.post("/api/conversations", json={}, headers=headers)).json()["id"]
                prior_wakes = len(wakes)
                prior_calls = len(llm.calls)
                front = await electron_probe(base, front_cid, access_token, other_conversation=other_cid)
                finished, abandoned = (front[key]["waitId"] for key in ("active", "abandoned"))
                await idle(front_cid, quiet=1.5)
                await server._external_wait_reconcile_once()
                front_ids = receipts(front_cid)
                for frontend_id in (finished, abandoned):
                    check(front_ids.count(f"task-event-xwait:{frontend_id}:registered") == 1,
                          f"one frontend registration receipt for {frontend_id}")
                check(front_ids.count(f"task-event-xwait:{finished}:terminal") == 1, "frontend completion receipt appears once")
                check(1 <= len(wakes) - prior_wakes <= 3, "frontend events used the background scheduler")
                front_context = json.dumps(llm.calls[prior_calls:], ensure_ascii=False)
                check("front-order-42" in front_context
                      and "synthetic-private-frontend-body" not in front_context,
                      "frontend completion reached the scripted LLM in the original conversation")
                check(receipts(other_cid) == [], "switched conversation received no events")
                frontend_path = f"/api/cobrowser/waits/{abandoned}"
                done = {"completion_id": "unauthorized", "outcome": "succeeded"}
                for operation, body in (("heartbeat", {}), ("complete", done)):
                    for auth, status in (({}, 401), ({"Authorization": "Bearer " + other_token}, 404),
                                         ({"Authorization": "Bearer " + reg["body"]["wait_token"]}, 403)):
                        check((await c.post(f"{frontend_path}/{operation}", headers=auth, json=body)).status_code == status,
                              f"frontend {operation} refused credentials with {status}")
                    check((await c.post(f"/api/external-waits/{abandoned}/{operation}",
                                        headers={"Authorization": "Bearer " + reg["body"]["wait_token"]}, json=body)).status_code == 404,
                          f"website credential cannot {operation} a frontend wait")
                    check((await c.post(f"/api/cobrowser/waits/{wait_id}/{operation}", headers=headers, json=body)).status_code == 404,
                          f"Flops credentials cannot {operation} a backend wait")
                cookie_only = await c.post(frontend_path + "/complete", headers={"Cookie": "estore_access_token=" + access_token}, json=done)
                check(cookie_only.status_code == 401, "frontend update requires an explicit bearer, even with a valid SSO cookie")
                before_expiry = len(wakes)
                deadline = get_conn().execute("SELECT lease_expires_at FROM external_wait WHERE id=?", (abandoned,)).fetchone()[0]
                await server._external_wait_reconcile_once(deadline + 0.01)
                await idle(front_cid, quiet=1.5)
                state = get_conn().execute("SELECT state FROM external_wait WHERE id=?", (abandoned,)).fetchone()[0]
                check(state == "expired", "closed frontend tab expired its real server lease")
                check(receipts(front_cid).count(f"task-event-xwait:{abandoned}:terminal") == 1, "expiry receipt appears once")
                check(len(wakes) == before_expiry, "frontend lease expiry did not wake")

            terminal_reply = replies[-1]["_msg_id"]
            terminal_anchor = replies[-1]["metadata"]["background_event_anchor"]
            regenerated = await c.post(
                f"/api/conversations/{cid}/chat_v2", headers=headers,
                json={"regenerate": True, "regenerate_reply_message_id": terminal_reply,
                      "confirm_non_latest_regenerate": True},
            )
            regenerated.raise_for_status()
            await idle(cid)
            history = get_conv_messages(cid)
            last_reply = history[-1]
            check(last_reply["role"] == "assistant" and last_reply["_msg_id"] != terminal_reply
                  and last_reply["metadata"]["background_event_anchor"] == terminal_anchor
                  and all(message["_msg_id"] != terminal_reply for message in history),
                  "standard reply regeneration replaced the exact reply and preserved its terminal receipt")
            check(receipts(cid).count(terminal_anchor) == 1, "regeneration did not duplicate the terminal receipt")

    finally:
        uv.should_exit = True
        await serve_task
    check(llm.attempts == len(llm.calls), "no extra scripted model attempts")
    print("ALL PASS")


if __name__ == "__main__":
    from scripts.test_sandbox import TestSandbox
    with TestSandbox():
        asyncio.run(amain())

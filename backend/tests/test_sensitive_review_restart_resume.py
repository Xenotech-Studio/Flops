"""sensitive_review / 授权挂起续跑：同进程复用、跨进程重启续跑、失败清理、授权与防重。

全部运行于 TestSandbox 隔离的临时 Redis + SQLite；不碰真实对话、不重启线上服务。
"""
import asyncio
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
import redis

from agent.conversation_system import flops_runner, interrupt_helpers, run_memory_snapshot
from agent.identity_system import storage
from agent.tools.sensitive.review import _get_ask_user_question_key, _get_sensitive_review_key
from flops_agent import RunStatus
from flops_agent.entities.query import Contributor
from flops_agent.entities.session import Session
from infra import redis_clients
from test_flops_agent_hooks import _mk_runner


@pytest.fixture
def env(monkeypatch):
    r = redis.Redis(decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    stubs = {
        "maybe_apply_dashscope_context_cache": lambda msgs, model: msgs,
        "wire_assistant_messages_for_model": lambda model, msgs, **kw: msgs,
        "strip_image_url_parts_for_nonvision_model": lambda msgs, model: msgs,
        "materialize_image_urls_as_base64_for_model": lambda msgs, model: msgs,
        "convert_nonfirst_system_to_user_for_local_models": lambda msgs, model: msgs,
        "balance_tool_calls_for_wire": lambda msgs: msgs,
        "stream_extra_kwargs_for_usage": lambda model: {},
        "get_model_vision_capabilities": lambda model: {},
        "thinking_kwargs_smart": lambda model, **kw: {},
        "default_thinking_strength_for_model": lambda model, **kw: "off",
        "get_litellm_model_and_kwargs": lambda model: (model, {}),
    }
    for name, stub in stubs.items():
        monkeypatch.setattr(flops_runner, name, stub)
    monkeypatch.setattr(flops_runner, "model_max_input_tokens_for", lambda mid: 200_000)
    monkeypatch.setattr(flops_runner, "spawn_push", lambda *a, **k: None)
    monkeypatch.setattr(flops_runner, "notify_pending_decision", lambda *a, **k: None)

    run_memory_snapshot._parked.clear()
    uid, aid = "sr-resume-" + uuid4().hex[:8], "default"
    storage.set_agentf_text(r, uid, f"{aid}/SOUL.md", "你是测试助手。")

    def put(text: str) -> None:
        storage.set_agentf_text(r, uid, f"{aid}/MEMORY.md", text)

    def make_runner(cid: str, run_id: str, *, resume_interaction: bool = False, meta_extra=None, messages=None):
        obj = _mk_runner()
        meta = {"bound_agent_id": aid, **(meta_extra or {})}
        sess = Session(cid, owner_id=uid, messages=list(messages or []), meta=meta)
        sess.suspended_field = "pending_user_interaction"
        obj.session = sess
        obj.chat_messages = sess.messages
        obj.query = SimpleNamespace(by=Contributor.ANSWER, content=None) if resume_interaction else None
        obj.bound_agent = aid
        obj.user_id, obj.conversation_id = uid, cid
        obj.chat_run_id = run_id
        obj.run = SimpleNamespace(id=run_id, stop_requested=False)
        obj.request_id = "req-" + run_id
        obj.request_start_time = 0.0
        obj.context = SimpleNamespace(
            internal_resume=False,
            internal_resume_run_id="",
            resume_user_interaction=resume_interaction,
            body={},
        )
        obj.resume_user_interaction = resume_interaction
        obj._run_model = lambda: "deepseek-chat"
        obj.model_for_user = "deepseek-chat"
        obj.available_tools = []
        obj._memory_snapshot = None
        obj._memory_snapshot_fallback = ""
        obj._interaction_resume_noop = False
        obj._interaction_resume_marker = None
        obj._interaction_resume_cleaned = False
        obj._thinking_selection = None
        obj._attempt_active = False

        async def _noop_async(*a, **k):
            return None

        obj._persist_suspend_truncation = _noop_async
        obj._stop_prefill_progress = _noop_async
        obj._stop_compaction_activity = _noop_async
        obj._publish_context_usage = _noop_async
        obj.notify_history_changed = _noop_async
        obj._reset_step_contexts = lambda: None

        async def project_messages():
            return [{"role": "user", "content": "hi"}]

        obj.project_messages = project_messages
        obj.runtime = SimpleNamespace(
            mark_session_suspended=lambda s, m: s.meta.__setitem__(s.suspended_field, dict(m)),
            database=None,
            run_store=None,
            agent=None,
        )
        obj._bind_memory_snapshot()
        return obj

    yield SimpleNamespace(r=r, uid=uid, aid=aid, put=put, make_runner=make_runner)
    run_memory_snapshot._parked.clear()


def _step(runner) -> str:
    runner._step_system_content = asyncio.run(runner._build_system_prompt_content([], [], [], []))
    kw = asyncio.run(runner._build_completion_kw())
    return kw["messages"][0]["content"]


def test_sensitive_review_same_worker_parks_and_reuses_snapshot(env, monkeypatch):
    """stage_safety_review 挂起后同进程续跑应复用原记忆快照，且不落 Redis。"""
    import agent.tools.sensitive.review as _sr

    monkeypatch.setattr(
        _sr,
        "review_sensitive_local_command",
        lambda *a, **k: {
            "decision": "need_confirm_after_warning",
            "reason": "dangerous command",
            "advice": "confirm first",
            "matched_rules": ["rm_rf"],
        },
    )
    env.put("审核挂起前-ORIG")
    r1 = env.make_runner("c1", "run1")
    assert "审核挂起前-ORIG" in _step(r1)

    tcd = [{"id": "tc_1", "type": "function", "function": {"name": "local_exec_command", "arguments": '{"command":"rm -rf /tmp/x"}'}}]
    asyncio.run(
        flops_runner.stage_safety_review(
            r1, 0, tcd, "local_exec_command", {"command": "rm -rf /tmp/x"},
            "rm -rf /tmp/x", "/tmp", ["rm_rf"], "need_confirm_after_warning",
            "dangerous", "confirm", None, r1.chat_messages,
        )
    )
    assert r1.safety_suspend is True
    marker = r1.session.meta["pending_user_interaction"]
    assert marker["kind"] == "sensitive_review"
    # 快照只在进程内存，不落 Redis
    assert (env.uid, "c1", "run1") in run_memory_snapshot._parked
    assert not env.r.keys("run_memory_snapshot:*")

    # 审批通过后，挂起期间记忆已更新，但同进程续跑仍复用原定格快照
    rid = marker["review_id"]
    rev_key = _get_sensitive_review_key(env.uid, "c1", rid)
    rec = json.loads(env.r.get(rev_key))
    rec["status"] = "approved"
    env.r.set(rev_key, json.dumps(rec))
    env.put("挂起期间新版-NEW")

    r2 = env.make_runner("c1", "run2", resume_interaction=True, meta_extra={"pending_user_interaction": marker})
    sys_text = _step(r2)
    assert "审核挂起前-ORIG" in sys_text
    assert "挂起期间新版-NEW" not in sys_text
    assert r2._memory_snapshot_fallback == ""


def test_authorization_suspend_same_worker_parks_and_reuses_snapshot(env):
    """stage_authorization_suspend（titles / conversation_access）挂起后同进程续跑应复用原记忆快照。"""
    env.put("授权挂起前-AUTH")
    r1 = env.make_runner("c2", "run1")
    assert "授权挂起前-AUTH" in _step(r1)

    tcd = [{"id": "tc_auth", "type": "function", "function": {"name": "request_conversation_access", "arguments": "{}"}}]
    marker = {
        "kind": "conversation_access",
        "tool_call_id": "tc_auth",
        "tool_name": "request_conversation_access",
        "access_request_id": "areq_1",
        "run_id": "run1",
        "created_at": "2026-12-01T00:00:00+00:00",
    }
    asyncio.run(flops_runner.stage_authorization_suspend(r1, 0, tcd, marker))
    assert (env.uid, "c2", "run1") in run_memory_snapshot._parked

    env.r.set(
        interrupt_helpers.conv_access_req_key(env.uid, "areq_1"),
        json.dumps({"status": "approved", "requester_conversation_id": "c2", "target_conversation_id": "c_target"}),
    )
    env.put("授权后新版-NEW")
    r2 = env.make_runner("c2", "run2", resume_interaction=True, meta_extra={"pending_user_interaction": r1.session.meta["pending_user_interaction"]})
    sys_text = _step(r2)
    assert "授权挂起前-AUTH" in sys_text and "授权后新版-NEW" not in sys_text


def test_stray_resume_while_pending_preserves_parked_snapshot(env):
    """审核仍处于 pending（用户未点击）时抢跑的 resume 不消费快照、不清标记，随后真正审批仍复用原快照。"""
    env.put("挂起前-PENDING")
    r1 = env.make_runner("c3", "run1")
    _step(r1)
    run_memory_snapshot.park(env.uid, "c3", "run1", r1._memory_snapshot)

    rev_key = _get_sensitive_review_key(env.uid, "c3", "rev_pend")
    env.r.set(rev_key, json.dumps({"review_id": "rev_pend", "status": "pending"}))
    marker = {
        "kind": "sensitive_review",
        "review_id": "rev_pend",
        "tool_call_id": "tc_p",
        "tool_name": "local_exec_command",
        "run_id": "run1",
    }

    # 抢跑 resume：应静默 no-op，不消费快照
    stray = env.make_runner("c3", "run_stray", resume_interaction=True, meta_extra={"pending_user_interaction": marker})
    assert stray._interaction_resume_noop is True
    plan = asyncio.run(stray.plan_step())
    assert plan.stop is True and plan.reason == "resume_user_interaction"
    assert (env.uid, "c3", "run1") in run_memory_snapshot._parked

    # 用户真正点击允许后，后续 resume 仍拿到原快照
    env.r.set(rev_key, json.dumps({"review_id": "rev_pend", "status": "approved"}))
    env.put("挂起后更新-NEW")
    real_resume = env.make_runner("c3", "run2", resume_interaction=True, meta_extra={"pending_user_interaction": marker})
    assert real_resume._interaction_resume_noop is False
    sys_text = _step(real_resume)
    assert "挂起前-PENDING" in sys_text and "挂起后更新-NEW" not in sys_text


def test_concurrent_duplicate_resume_claims_single_flight(env):
    """两条并发 resume_user_interaction 竞争同一挂起标记：仅第一条认领，第二条静默收束。"""
    rev_key = _get_sensitive_review_key(env.uid, "c4", "rev_dup")
    env.r.set(rev_key, json.dumps({"review_id": "rev_dup", "status": "approved"}))
    marker = {
        "kind": "sensitive_review",
        "review_id": "rev_dup",
        "tool_call_id": "tc_dup",
        "tool_name": "local_exec_command",
        "run_id": "run1",
    }
    first = env.make_runner("c4", "run_a", resume_interaction=True, meta_extra={"pending_user_interaction": marker})
    second = env.make_runner("c4", "run_b", resume_interaction=True, meta_extra={"pending_user_interaction": marker})
    assert first._interaction_resume_noop is False
    assert second._interaction_resume_noop is True
    plan = asyncio.run(second.plan_step())
    assert plan.stop is True


def test_failed_resume_clears_matching_review_and_pairs_tool_result(env):
    """续跑在 apply_answer 之前失败：清理匹配挂起标记与审核记录，并补齐配对 tool 结果；不执行原工具。"""
    rev_key = _get_sensitive_review_key(env.uid, "c5", "rev_fail")
    env.r.set(rev_key, json.dumps({"review_id": "rev_fail", "status": "approved"}))
    marker = {
        "kind": "sensitive_review",
        "review_id": "rev_fail",
        "tool_call_id": "tc_fail",
        "tool_name": "local_exec_command",
        "run_id": "run_old_expired",  # 原 run meta 不存在也必须能清掉
    }
    persisted_meta = {"pending_user_interaction": dict(marker), "bound_agent_id": env.aid}
    persisted_msgs = []

    class _FakeDB:
        def load_meta(self, cid, *, owner_id=""):
            return dict(persisted_meta)

        def patch_meta(self, cid, patch, *, owner_id=""):
            for k, v in patch.items():
                if v is None:
                    persisted_meta.pop(k, None)
                else:
                    persisted_meta[k] = v

    messages = [
        {"role": "user", "content": "delete tmp"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "tc_fail", "type": "function", "function": {"name": "local_exec_command", "arguments": "{}"}}]},
    ]
    r2 = env.make_runner(
        "c5", "run2",
        resume_interaction=True,
        meta_extra={"pending_user_interaction": dict(marker)},
        messages=messages,
    )
    r2.runtime.database = _FakeDB()
    r2._error_message = "授权已失效"

    async def fake_persist():
        persisted_msgs.clear()
        persisted_msgs.extend(r2.session.messages)

    r2.persist = fake_persist
    asyncio.run(r2.finalize(RunStatus.FAILED))

    assert "pending_user_interaction" not in persisted_meta
    assert r2.session.pending_interaction is None
    assert env.r.get(rev_key) is None
    tool_msgs = [m for m in persisted_msgs if m.get("role") == "tool" and m.get("tool_call_id") == "tc_fail"]
    assert len(tool_msgs) == 1
    body = json.loads(tool_msgs[0]["content"])
    assert body["status"] == "resume_aborted" and body["executed"] is False


def test_failed_resume_never_clears_newer_review(env):
    """会话已有更新的审核挂起时，旧续跑失败清理绝不误清新审核与新审核记录。"""
    old_rev_key = _get_sensitive_review_key(env.uid, "c6", "rev_old")
    new_rev_key = _get_sensitive_review_key(env.uid, "c6", "rev_new")
    env.r.set(old_rev_key, json.dumps({"review_id": "rev_old", "status": "approved"}))
    env.r.set(new_rev_key, json.dumps({"review_id": "rev_new", "status": "pending"}))
    old_marker = {
        "kind": "sensitive_review",
        "review_id": "rev_old",
        "tool_call_id": "tc_old",
        "tool_name": "local_exec_command",
        "run_id": "run1",
    }
    new_marker = {
        "kind": "sensitive_review",
        "review_id": "rev_new",
        "tool_call_id": "tc_new",
        "tool_name": "local_exec_command",
        "run_id": "run3",
    }
    persisted_meta = {"pending_user_interaction": dict(new_marker), "bound_agent_id": env.aid}

    class _FakeDB:
        def load_meta(self, cid, *, owner_id=""):
            return dict(persisted_meta)

        def patch_meta(self, cid, patch, *, owner_id=""):
            for k, v in patch.items():
                if v is None:
                    persisted_meta.pop(k, None)
                else:
                    persisted_meta[k] = v

    r_old = env.make_runner("c6", "run2", resume_interaction=True, meta_extra={"pending_user_interaction": dict(old_marker)})
    r_old.runtime.database = _FakeDB()
    asyncio.run(r_old.finalize(RunStatus.FAILED))

    # 新审核与新审核记录完好无损
    assert persisted_meta["pending_user_interaction"] == new_marker
    assert json.loads(env.r.get(new_rev_key))["status"] == "pending"


def test_binding_revision_change_invalidates_frozen_snapshot(env):
    """解绑再重绑同名 agent（agent_binding_revision 变化）也不复用旧快照，按当前权限重读。"""
    env.put("重绑前-V1")
    r1 = env.make_runner("c7", "run1", meta_extra={"agent_binding_revision": "rev-1"})
    assert "重绑前-V1" in _step(r1)
    run_memory_snapshot.park(env.uid, "c7", "run1", r1._memory_snapshot)

    env.put("重绑后-V2")
    r2 = env.make_runner(
        "c7", "run2",
        resume_interaction=True,
        meta_extra={
            "agent_binding_revision": "rev-2",
            "pending_user_interaction": {"run_id": "run1", "kind": "sensitive_confirm"},
        },
    )
    sys_text = _step(r2)
    assert "重绑后-V2" in sys_text and "重绑前-V1" not in sys_text
    assert r2._memory_snapshot_fallback == "access_changed"


def test_atomic_transition_pending_record_single_winner(env):
    """Redis WATCH/MULTI/EXEC 原子流转：并发提交同一 pending 记录至多成功一次。"""
    key = _get_sensitive_review_key(env.uid, "c8", "rev_atom")
    env.r.set(key, json.dumps({"review_id": "rev_atom", "status": "pending"}))

    import concurrent.futures

    def _try_approve(_i: int):
        r_local = redis.Redis(decode_responses=True)
        ok, _rec, st = interrupt_helpers.atomic_transition_pending_record(
            r_local,
            key,
            ttl_seconds=300,
            transform=lambda rec: (
                (None, rec.get("status"))
                if rec.get("status") != "pending"
                else ({**rec, "status": "approved"}, "approved")
            ),
        )
        return ok, st

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_try_approve, range(8)))

    winners = [ok for ok, _ in results if ok]
    assert len(winners) == 1
    assert json.loads(env.r.get(key))["status"] == "approved"


def test_sensitive_review_real_cross_process_restart_resume_e2e():
    """真实端到端跨进程重启测试（TestSandbox 隔离）：
    子进程 1：真实 chat_v2 → sensitive_review 挂起 → 退出（进程内快照彻底消失）；
    重启间隙：更新 MEMORY.md + 删除原 run meta（模拟超 30min 过期）；
    子进程 2（全新独立 Python 进程）：
      - 异用户 POST /safety/decision 被 404 拒绝、挂起完整保留；
      - 并发两次 POST /safety/decision (approve) → 仅一次流转、获批工具精确执行 1 次；
      - 无快照不阻断续跑，读取最新记忆并固定到本轮后续 step；
      - 最终 run=done、pending_user_interaction 已清、review key 已清、tool_call/tool_result 精确配对、无快照落库。
    """
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    uid = "sr-e2e-" + uuid4().hex[:8]
    other_uid = "sr-e2e-other-" + uuid4().hex[:8]

    phase1_code = f"""
import asyncio, json, os, sys
os.environ["FLOPS_MEMORY_STEWARD"] = "0"
repo = {repo_root!r}
sys.path.insert(0, os.path.join(repo, "backend", "tests"))
sys.path.insert(0, os.path.join(repo, "backend"))
sys.path.insert(0, repo)
sys.path.insert(0, os.path.join(repo, "backend", "flops_agent", "src"))
import config
config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = os.path.join(os.environ["FLOPS_TEST_ROOT"], "transport-private.pem")

import httpx, redis
import server
from agent.conversation_system import flops_runner, run_memory_snapshot
from agent.conversation_system.reply_recommendations import RECOMMENDATION_MODEL_KWARG
from agent.identity_system import storage
from agent.llm_system import user_provider_keys as _upk
from agent.tools import chat_dispatch
from agent.tools.sensitive import review as _sr
from subsystems.user_system import user_apis as _uapis
from server_golden_harness import DEVICE_ID, _ScriptedLLM, _chunk, _tc

class _LLM(_ScriptedLLM):
    def __init__(self, scripts):
        super().__init__(scripts)
        self.systems = []
    async def acompletion(self, **kw):
        if RECOMMENDATION_MODEL_KWARG in kw:
            async def _e():
                if False: yield None
            return _e()
        msgs = kw.get("messages") or []
        self.systems.append(str(msgs[0].get("content") or "") if msgs else "")
        return await super().acompletion(**kw)

async def main():
    server.app.state.redis_user = redis.Redis(
        host=os.getenv("FLOWSYS_REDIS_HOST", _uapis.REDIS_HOST),
        port=int(os.getenv("FLOWSYS_REDIS_PORT", _uapis.REDIS_PORT)),
        db=int(os.getenv("FLOWSYS_REDIS_DB", _uapis.REDIS_USER_DB)),
        decode_responses=False,
    )
    server._video_preview_recover_pending_on_boot = lambda r: None
    server.startup_event()
    _upk.set_user_provider_key({uid!r}, "deepseek", "sk-e2e-fake")
    server._suggest_conversation_title_sync = lambda *a, **k: (False, "", None)
    server.app.dependency_overrides[server.get_current_user_id] = lambda: {uid!r}

    # 模拟本地工具返回 requires_double_check，且安全检察员判 need_confirm_after_warning
    async def fake_execute(call, ctx):
        args = json.loads(call.function.arguments or "{{}}")
        if call.function.name == "local_exec_command" and not args.get("__double_check_approved"):
            return {{
                "requires_double_check": True,
                "decision": "need_confirm_after_warning",
                "reason": "dangerous rm",
                "advice": "ask user",
                "command": args.get("command", ""),
                "cwd": args.get("cwd", "/tmp"),
                "matched_rules": ["rm_rf"],
            }}
        return {{"success": True, "stdout": "unexpected"}}

    flops_runner._flops_tool_executor.execute = fake_execute
    _sr.review_sensitive_local_command = lambda *a, **k: {{
        "decision": "need_confirm_after_warning",
        "reason": "dangerous rm",
        "advice": "ask user",
        "matched_rules": ["rm_rf"],
    }}

    r = server.redis_client_user
    storage.set_agentf_text(r, {uid!r}, "default/SOUL.md", "你是测试助手。")
    storage.set_agentf_text(r, {uid!r}, "default/MEMORY.md", "进程1旧记忆-OLD")

    llm = _LLM([[_chunk(tool_calls=[_tc(0, "tc_sr_1", "local_exec_command", json.dumps({{"command": "rm -rf /tmp/demo", "cwd": "/tmp"}}))])]])
    chat_dispatch.set_llm_stream_client(llm)

    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://e2e", timeout=60.0) as client:
        H = {{"X-Flops-Device-Id": DEVICE_ID}}
        resp = await client.post("/api/conversations", json={{}}, headers=H)
        resp.raise_for_status()
        cid = resp.json()["id"]
        llm.run_ctx = {{"server": server, "user_id": {uid!r}, "conversation_id": cid}}
        async with client.stream("POST", f"/api/conversations/{{cid}}/chat_v2",
                                 json={{"message": "run rm", "device_id": DEVICE_ID}}, headers=H) as s:
            s.raise_for_status()
            async for _ in s.aiter_bytes():
                pass
        for _ in range(80):
            rid = server._chatv2_store.get_latest_run_id({uid!r}, cid)
            m = server._chatv2_store.get_meta(rid) if rid else None
            if m is not None and m.status == "suspended":
                break
            await asyncio.sleep(0.1)

    marker = server._get_pending_user_interaction({uid!r}, cid)
    assert marker and marker.get("kind") == "sensitive_review", f"bad marker: {{marker}}"
    assert "进程1旧记忆-OLD" in llm.systems[0]
    assert not r.keys("run_memory_snapshot:*"), "snapshot must NOT be persisted to Redis"
    # 模拟重启前原 run meta 已过 30min TTL 消失
    orig_rid = marker["run_id"]
    r.delete(f"chatv2:run:{{orig_rid}}:meta")
    # 重启间隙更新记忆
    storage.set_agentf_text(r, {uid!r}, "default/MEMORY.md", "进程2最新记忆-LIVE")
    print("PHASE1_OUT:" + json.dumps({{"cid": cid, "review_id": marker["review_id"], "orig_rid": orig_rid}}))

asyncio.run(main())
"""
    p1 = subprocess.run([sys.executable, "-c", phase1_code], capture_output=True, text=True, timeout=60)
    assert p1.returncode == 0, f"phase1 failed:\nSTDOUT:\n{p1.stdout}\nSTDERR:\n{p1.stderr}"
    out_line = next(line for line in p1.stdout.splitlines() if line.startswith("PHASE1_OUT:"))
    info = json.loads(out_line.removeprefix("PHASE1_OUT:"))
    cid, review_id = info["cid"], info["review_id"]

    phase2_code = f"""
import asyncio, json, os, sys
os.environ["FLOPS_MEMORY_STEWARD"] = "0"
repo = {repo_root!r}
sys.path.insert(0, os.path.join(repo, "backend", "tests"))
sys.path.insert(0, os.path.join(repo, "backend"))
sys.path.insert(0, repo)
sys.path.insert(0, os.path.join(repo, "backend", "flops_agent", "src"))
import config
config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = os.path.join(os.environ["FLOPS_TEST_ROOT"], "transport-private.pem")

import httpx, redis
import server
from agent.conversation_system import flops_runner, interrupt_helpers, run_memory_snapshot
from agent.conversation_system.reply_recommendations import RECOMMENDATION_MODEL_KWARG
from agent.identity_system import storage
from agent.llm_system import user_provider_keys as _upk
from agent.tools import chat_dispatch
from subsystems.user_system import user_apis as _uapis
from server_golden_harness import DEVICE_ID, _ScriptedLLM, _chunk, _tc

class _LLM(_ScriptedLLM):
    def __init__(self, scripts, on_step):
        super().__init__(scripts)
        self.systems = []
        self._on_step = on_step
    async def acompletion(self, **kw):
        if RECOMMENDATION_MODEL_KWARG in kw:
            async def _e():
                if False: yield None
            return _e()
        msgs = kw.get("messages") or []
        self.systems.append(str(msgs[0].get("content") or "") if msgs else "")
        self._on_step(len(self.systems))
        return await super().acompletion(**kw)

async def main():
    assert len(run_memory_snapshot._parked) == 0, "fresh process must start with empty _parked"
    server.app.state.redis_user = redis.Redis(
        host=os.getenv("FLOWSYS_REDIS_HOST", _uapis.REDIS_HOST),
        port=int(os.getenv("FLOWSYS_REDIS_PORT", _uapis.REDIS_PORT)),
        db=int(os.getenv("FLOWSYS_REDIS_DB", _uapis.REDIS_USER_DB)),
        decode_responses=False,
    )
    server._video_preview_recover_pending_on_boot = lambda r: None
    server.startup_event()
    _upk.set_user_provider_key({uid!r}, "deepseek", "sk-e2e-fake")
    server._suggest_conversation_title_sync = lambda *a, **k: (False, "", None)
    who = {{"uid": {uid!r}}}
    server.app.dependency_overrides[server.get_current_user_id] = lambda: who["uid"]

    exec_log = []

    async def counting_execute_tool(call, **kw):
        args = json.loads(call.function.arguments or "{{}}")
        exec_log.append((call.id, call.function.name, bool(args.get("__double_check_approved"))))
        await asyncio.sleep(0.05)
        return {{"success": True, "stdout": "deleted ok"}}

    flops_runner.execute_tool = counting_execute_tool

    async def counting_runner_execute(call, ctx):
        if call.function.name == "benign_step2":
            return {{"success": True, "ok": "step2"}}
        return {{"success": True}}

    flops_runner._flops_tool_executor.execute = counting_runner_execute
    r = server.redis_client_user

    def on_step(n):
        # 第一步拿到最新记忆后，立刻再改 MEMORY.md；第二步必须沿用第一步定格的记忆！
        if n == 1:
            storage.set_agentf_text(r, {uid!r}, "default/MEMORY.md", "本轮中途写入-MIDTURN")

    llm = _LLM([
        [_chunk(tool_calls=[_tc(0, "tc_benign_2", "benign_step2", "{{}}")])],
        [_chunk(content="All done after restart.")],
    ], on_step=on_step)
    llm.run_ctx = {{"server": server, "user_id": {uid!r}, "conversation_id": {cid!r}}}
    chat_dispatch.set_llm_stream_client(llm)

    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://e2e", timeout=60.0) as client:
        H = {{"X-Flops-Device-Id": DEVICE_ID}}
        # 1) 异用户越权提交必须被拒、不执行工具、挂起保持原样
        who["uid"] = {other_uid!r}
        r_unauth = await client.post(
            f"/api/conversations/{cid}/safety/decision",
            json={{"review_id": {review_id!r}, "decision": "approve"}},
            headers=H,
        )
        who["uid"] = {uid!r}
        assert r_unauth.status_code == 404, r_unauth.status_code
        assert exec_log == []
        assert server._get_pending_user_interaction({uid!r}, {cid!r}) is not None

        # 2) 并发重复提交两次 approve
        r_a, r_b = await asyncio.gather(
            client.post(f"/api/conversations/{cid}/safety/decision",
                        json={{"review_id": {review_id!r}, "decision": "approve"}}, headers=H),
            client.post(f"/api/conversations/{cid}/safety/decision",
                        json={{"review_id": {review_id!r}, "decision": "approve"}}, headers=H),
        )
        assert r_a.status_code == 200 and r_b.status_code == 200
        msgs_resp = sorted([r_a.json()["message"], r_b.json()["message"]])
        assert msgs_resp == ["Review already resolved", "Review decision accepted"], msgs_resp

        # 等续跑完结
        for _ in range(100):
            rid = server._chatv2_store.get_latest_run_id({uid!r}, {cid!r})
            m = server._chatv2_store.get_meta(rid) if rid else None
            if m is not None and m.status in ("done", "failed", "stopped"):
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.3)

    rid = server._chatv2_store.get_latest_run_id({uid!r}, {cid!r})
    meta = server._chatv2_store.get_meta(rid)
    assert meta is not None and meta.status == "done", f"unexpected status: {{meta}}"
    # 获批工具精确执行 1 次且带 __double_check_approved=True
    assert exec_log == [("tc_sr_1", "local_exec_command", True)], f"bad exec_log: {{exec_log}}"
    # 续跑读到最新记忆，并在本轮第二步保持定格（不吃本轮中途写入）
    assert len(llm.systems) == 2, f"expected 2 LLM calls, got {{len(llm.systems)}}"
    assert "进程2最新记忆-LIVE" in llm.systems[0] and "进程1旧记忆-OLD" not in llm.systems[0]
    assert "进程2最新记忆-LIVE" in llm.systems[1] and "本轮中途写入-MIDTURN" not in llm.systems[1]
    # 挂起标记与审核记录均已清理
    assert server._get_pending_user_interaction({uid!r}, {cid!r}) is None
    assert r.get(f"sensitive_review:{uid}:{cid}:{review_id}") is None
    # 消息 tool_call / tool_result 精确配对
    conv = server.hybrid_store.load_merged_conversation(r, {uid!r}, {cid!r}) or {{}}
    sr_results = [m for m in conv.get("messages", []) if m.get("role") == "tool" and m.get("tool_call_id") == "tc_sr_1"]
    assert len(sr_results) == 1, f"expected 1 tool result, got {{len(sr_results)}}"
    assert not r.keys("run_memory_snapshot:*"), "snapshot must NOT be persisted to Redis"
    print("PHASE2_OK")

asyncio.run(main())
"""
    p2 = subprocess.run([sys.executable, "-c", phase2_code], capture_output=True, text=True, timeout=60)
    assert p2.returncode == 0, f"phase2 failed:\nSTDOUT:\n{p2.stdout}\nSTDERR:\n{p2.stderr}"
    assert "PHASE2_OK" in p2.stdout

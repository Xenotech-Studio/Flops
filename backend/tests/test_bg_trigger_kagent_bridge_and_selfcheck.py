"""_maybe_spawn_background_run_for_task 两处修复的单测：

B（K_agent keystash 桥下沉）：非加密 conv + 加密绑定 agent、事件不带 k_agent_wire 时，本函数（不再只是
   subagent 完成路径）也应按 conv 级 keystash 键 kagent:sa:conv:{cid} peek 回 K_agent、set 进 contextvar、
   以 internal_key_reuse 起 run；keystash 也缺则 SKIP-SPAWN（不发注定 400 的自调用）。
   冻结的 bug：executor 非 subagent 事件（如浏览器下载 bdl-*）走 9966 那条只带事件 wire、不桥 K_agent
   → chat_stream 400「encrypted target requires k_agent_wire」→ run 不起（conv 94c595 反复栽）。

A（自检去竞态）：self-call 只 spawn 驱动任务即返回、entry-drain 在异步任务里；自检若同协程立刻读 LLEN 是
   竞态，会把「run 已落地、异步 drain 未及」误报成未落地。改判据后：self-call 未抛错且 run 真落地
   （active_chat_v2_run_id 且 is_active）→ 不 WARN；self-call 抛错（400/EXC）→ 仍 WARN。

用真实 Redis(db=7) 一次性键 + 真实 keystash + contextvar，monkeypatch chat_stream / 落库 / 会话加载 捕获决策。
"""
import asyncio
import contextlib
import json
import logging
import os
import sys
import uuid

import pytest

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_BACKEND)
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ROOT)

import server
from fastapi import HTTPException
from redis import Redis
from infra import redis_clients
from agent.crypto_system import keystash as _keystash
from agent.crypto_system.crypto_context import get_active_kagent
from agent.identity_system.storage import _agent_record_key
from agent.conversation_system.store import pending_task_events_key

r = Redis(db=7, decode_responses=True)

UID = "u_test_bg_trigger"
KAGENT = b"A" * 32


# hybrid_store 在测试环境（无 SQLite conv: 索引）对 legacy-only 会话返回 None → _maybe_spawn 早退。
# 全局改成直接读 legacy key（本函数随后 _merge 也读同一 key，一致）。A 测各自再覆盖。
def _load_from_legacy(redis, uid, cid):
    raw = r.get(f"conversation:{uid}:{cid}")
    return json.loads(raw) if raw else None


@contextlib.contextmanager
def _isolated_globals():
    """Swap the server collaborators for this module only, then restore them.

    These used to be assigned at import time and never restored, which made
    every later test in the session read conversation meta through the
    legacy-only loader (e.g. manual compaction then 404'd).
    """
    saved = (
        redis_clients.redis_client_user,
        server.redis_client_user,
        server.hybrid_store.load_conversation_meta,
    )
    redis_clients.redis_client_user = r
    server.redis_client_user = r
    server.hybrid_store.load_conversation_meta = _load_from_legacy
    try:
        yield
    finally:
        (
            redis_clients.redis_client_user,
            server.redis_client_user,
            server.hybrid_store.load_conversation_meta,
        ) = saved


@pytest.fixture(autouse=True)
def _module_globals():
    with _isolated_globals():
        yield


class _LogCap(logging.Handler):
    def __init__(self):
        super().__init__()
        self.msgs = []

    def emit(self, record):
        try:
            self.msgs.append(record.getMessage())
        except Exception:
            pass

    def has(self, needle):
        return any(needle in m for m in self.msgs)


class _Patched:
    """临时替换 server 上的协作者，退出时还原。"""

    def __init__(self, **attrs):
        self.attrs = attrs
        self.orig = {}

    def __enter__(self):
        for k, v in self.attrs.items():
            self.orig[k] = getattr(server, k)
            setattr(server, k, v)
        return self

    def __exit__(self, *a):
        for k, v in self.orig.items():
            setattr(server, k, v)


def _mk_capture_chat_stream(raise_status=None):
    cap = {}

    async def fake(*, conversation_id, request, http_request, user_id, x_flops_device_id):
        cap["called"] = True
        cap["body"] = dict(request)
        cap["kagent_in_ctx"] = get_active_kagent() is not None
        if raise_status is not None:
            raise HTTPException(status_code=raise_status, detail="encrypted target requires k_agent_wire in chat_v2 body")

    return fake, cap


# ── B：K_agent keystash 桥 ────────────────────────────────────────────────────

def _run_spawn(conv, k_conv_wire=None, k_agent_wire=None):
    asyncio.run(
        server._maybe_spawn_background_run_for_task(UID, conv, k_conv_wire, k_agent_wire)
    )


def _setup_conv(conv, *, conv_encrypted, agent_id=None, agent_encrypted=False):
    meta = {"encrypted": conv_encrypted}
    if agent_id is not None:
        meta["bound_agent_id"] = agent_id
        r.set(_agent_record_key(UID, agent_id), json.dumps({"encrypted": agent_encrypted}))
    r.set(f"conversation:{UID}:{conv}", json.dumps(meta))
    return meta


def _teardown_conv(conv, agent_id=None):
    r.delete(f"conversation:{UID}:{conv}", pending_task_events_key(UID, conv))
    if agent_id is not None:
        r.delete(_agent_record_key(UID, agent_id))
    try:
        _keystash.evict(server._subagent_spawner_keystash_names_conv(conv)[1])
    except Exception:
        pass


def _common_patches(chat_fake, log_cap):
    # 落库 stub：清空队列（模拟 path A drain），返回 1；不真写消息。
    def _persist_stub(uid, cid):
        r.delete(pending_task_events_key(uid, cid))
        return 1

    # meta 加载走真实 legacy key；_merge 保留真实（读同一 legacy key，一致）。
    # 挂起门禁：无 pending 交互。
    return _Patched(
        chat_stream=chat_fake,
        _persist_pending_task_events_now=_persist_stub,
        _get_live_pending_user_interaction=lambda *a, **k: None,
    ), log_cap


def test_bridge_hits_when_keystash_has_kagent():
    """非加密 conv + 加密 agent + keystash 有 conv 级 K_agent → 起 run（reuse），K_agent 进 contextvar。"""
    conv = "test_" + uuid.uuid4().hex
    aid = "test_" + uuid.uuid4().hex
    _setup_conv(conv, conv_encrypted=False, agent_id=aid, agent_encrypted=True)
    _keystash.put(server._subagent_spawner_keystash_names_conv(conv)[1], KAGENT, ttl_seconds=300)
    r.rpush(pending_task_events_key(UID, conv), json.dumps({"type": "task_finished"}))
    chat_fake, cap = _mk_capture_chat_stream()
    log_cap = _LogCap()
    server._bg_trigger_log.addHandler(log_cap)
    patch, _ = _common_patches(chat_fake, log_cap)
    try:
        with patch:
            _run_spawn(conv)
        assert cap.get("called"), "应发起自调用（keystash 供 K_agent）"
        assert cap.get("body", {}).get("internal_key_reuse") is True, "应带 internal_key_reuse 复用 ambient K_agent"
        assert cap.get("kagent_in_ctx") is True, "自调用时 K_agent 必须已 set 进 contextvar"
        assert log_cap.has("keystash 兜底命中（加密 agent conv 级 K_agent）")
    finally:
        server._bg_trigger_log.removeHandler(log_cap)
        _teardown_conv(conv, aid)


def test_bridge_miss_skips_spawn():
    """非加密 conv + 加密 agent + keystash 无 K_agent → SKIP-SPAWN，不发注定 400 的自调用。"""
    conv = "test_" + uuid.uuid4().hex
    aid = "test_" + uuid.uuid4().hex
    _setup_conv(conv, conv_encrypted=False, agent_id=aid, agent_encrypted=True)  # 不寄存 K_agent
    r.rpush(pending_task_events_key(UID, conv), json.dumps({"type": "task_finished"}))
    chat_fake, cap = _mk_capture_chat_stream()
    log_cap = _LogCap()
    server._bg_trigger_log.addHandler(log_cap)
    patch, _ = _common_patches(chat_fake, log_cap)
    try:
        with patch:
            _run_spawn(conv)
        assert not cap.get("called"), "缺 K_agent 应 SKIP-SPAWN，不调用 chat_stream（避免 400）"
        assert log_cap.has("SKIP-SPAWN(加密 agent 缺 K_agent")
    finally:
        server._bg_trigger_log.removeHandler(log_cap)
        _teardown_conv(conv, aid)


def test_plain_agent_no_bridge():
    """非加密 conv + 非加密 agent → 正常起 run，不桥 K_agent、不带 internal_key_reuse。"""
    conv = "test_" + uuid.uuid4().hex
    aid = "test_" + uuid.uuid4().hex
    _setup_conv(conv, conv_encrypted=False, agent_id=aid, agent_encrypted=False)
    r.rpush(pending_task_events_key(UID, conv), json.dumps({"type": "task_finished"}))
    chat_fake, cap = _mk_capture_chat_stream()
    log_cap = _LogCap()
    server._bg_trigger_log.addHandler(log_cap)
    patch, _ = _common_patches(chat_fake, log_cap)
    try:
        with patch:
            _run_spawn(conv)
        assert cap.get("called"), "非加密全直连应起 run"
        assert not cap.get("body", {}).get("internal_key_reuse"), "无钥场景不带 internal_key_reuse"
    finally:
        server._bg_trigger_log.removeHandler(log_cap)
        _teardown_conv(conv, aid)


# ── A：自检去竞态 ─────────────────────────────────────────────────────────────

class _FakeActiveRun:
    async def is_active(self):
        return True


def _run_selfcheck_case(conv, *, raise_status, run_landed):
    """加密 conv（path A 因无 ctx K_conv 被跳过 → 队列留存 → 触发自检）。
    raise_status: chat_stream 是否抛（模拟 400）。run_landed: 自检复查时是否呈现活跃 run。"""
    r.rpush(pending_task_events_key(UID, conv), json.dumps({"type": "task_finished"}))
    chat_fake, cap = _mk_capture_chat_stream(raise_status=raise_status)
    log_cap = _LogCap()
    server._bg_trigger_log.addHandler(log_cap)

    calls = {"n": 0}

    def _load_meta(uid, cid_or_client=None, cid=None):
        # server.hybrid_store.load_conversation_meta(redis, uid, cid) —— 位置参
        calls["n"] += 1
        meta = {"encrypted": True}
        # 首次（precheck）不带 active run（否则 active-run 门禁直接 SKIP）；自检复查时按需带上。
        if calls["n"] >= 2 and run_landed:
            meta["active_chat_v2_run_id"] = "rid-landed"
        return meta

    async def _get_run(uid, cid, rid):
        return _FakeActiveRun() if run_landed else None

    patch = _Patched(
        chat_stream=chat_fake,
        _get_live_pending_user_interaction=lambda *a, **k: None,
        _merge_conv_meta_from_redis_meta_key=lambda *a, **k: None,
        _chat_v2_get_run=_get_run,
    )
    # hybrid_store 是模块对象，单独打其方法
    orig_load = server.hybrid_store.load_conversation_meta
    server.hybrid_store.load_conversation_meta = lambda redis, uid, cid: _load_meta(uid, cid)
    try:
        with patch:
            asyncio.run(server._maybe_spawn_background_run_for_task(UID, conv, "kconv-wire", None))
        return cap, log_cap
    finally:
        server.hybrid_store.load_conversation_meta = orig_load
        server._bg_trigger_log.removeHandler(log_cap)
        r.delete(pending_task_events_key(UID, conv))


def test_selfcheck_silent_when_run_lands():
    """假警报消除：self-call 未抛错 + run 真落地（active run）→ 不打 SELF-CHECK 未落地。"""
    conv = "test_" + uuid.uuid4().hex
    cap, log_cap = _run_selfcheck_case(conv, raise_status=None, run_landed=True)
    assert cap.get("called"), "应发起自调用"
    assert not log_cap.has("自调用未落地"), "run 已落地时不应误报未落地"


def test_selfcheck_warns_when_selfcall_raises():
    """真失败保留：self-call 抛 400 → 仍报 SELF-CALL HTTP 400 且 SELF-CHECK 未落地(self_call_raised=True)。"""
    conv = "test_" + uuid.uuid4().hex
    cap, log_cap = _run_selfcheck_case(conv, raise_status=400, run_landed=False)
    assert log_cap.has("SELF-CALL HTTP 400"), "400 应单独 WARN"
    assert log_cap.has("自调用未落地"), "真未落地应 WARN"
    assert log_cap.has("self_call_raised=True"), "自检应标注 self_call_raised=True"


if __name__ == "__main__":
    for fn in [
        test_bridge_hits_when_keystash_has_kagent,
        test_bridge_miss_skips_spawn,
        test_plain_agent_no_bridge,
        test_selfcheck_silent_when_run_lands,
        test_selfcheck_warns_when_selfcall_raises,
    ]:
        with _isolated_globals():
            fn()
        print("PASS", fn.__name__)
    print("ALL PASS")

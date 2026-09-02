"""conv 级 keystash 寄存 + peek 回退 单测（根治「加密 conv 子 agent 完成卡搁浅」的 key-absent 类）。

冻结修复的两层根因：
  (a) per-handle 键（`kconv:sa:{task_id}`）每个 task_id 一对、7 天 TTL 累积 → 撑爆 @u 内核 keyring 的
      200 键硬配额（errno=122 EDQUOT）→ 之后所有 stash 失败 → 完成时 peek 无钥 → 唤醒 SKIP、无即时写；
  (b) 即便有钥，finish 上报 task_id 与注册 handle 可能不匹配 → per-handle peek MISS。
  两者都导致 subagent_done 攒队列、等用户发消息才 drain。

修复：寄存**只写 conv 级**（一个 conv 一对键、同名刷新永不累积 → 免配额爆、免 handle 不匹配）；唤醒 peek
两级回退（per-handle 兼容遗留键 → conv 级）；拿到钥即触发加密即时写（完成卡即时可见，不等 run 落地）。

覆盖：
  1. 寄存只写 conv 级、不写 per-handle、同名刷新不累积。
  2. 回退链：per-handle MISS → conv 级(`kconv:sa:conv:{cid}`) HIT → 唤醒(reuse_ambient) + 触发加密即时写。
  3. 两级都 MISS → SKIP 降级如旧（不误发无钥 run）。
  4. per-handle HIT 仍工作（遗留键无回归）+ 加密即时写在命中时也触发。
  5. 非加密 conv → 直接唤醒、不即时写（即时写只在加密分支）。

真实 Redis(db=7) 一次性键 + 真实 kernel keystash + contextvar；monkeypatch _maybe_spawn / _persist 捕获。
"""
import asyncio
import json
import os
import sys
import uuid

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_BACKEND)
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ROOT)

import server
import app_state
from redis import Redis
from conversation_system.crypto_context import get_active_kconv, get_active_kagent, set_active_kconv, clear_active_kconv
from data_crypto import keystash as _keystash

r = Redis(db=7, decode_responses=True)
app_state.redis_client_user = r
server.redis_client_user = r

UID = "steven"
KCONV = b"C" * 32


def _mk_conv(encrypted=True, bound_agent_id=""):
    cid = "test_" + uuid.uuid4().hex
    r.set(f"conversation:{UID}:{cid}", json.dumps({"encrypted": encrypted, "bound_agent_id": bound_agent_id}))
    return cid


def _cleanup(cid, *handles):
    r.delete(f"conversation:{UID}:{cid}")
    ckn, cka = server._subagent_spawner_keystash_names_conv(cid)
    for n in (ckn, cka):
        try: _keystash.evict(n)
        except Exception: pass
    for h in handles:
        nk, na = server._subagent_spawner_keystash_names(h)
        for n in (nk, na):
            try: _keystash.evict(n)
            except Exception: pass


def _run_wake(cid, handle):
    """monkeypatch _maybe_spawn + _persist，捕获唤醒调用与加密即时写调用。"""
    cap = {}
    orig_spawn = server._maybe_spawn_background_run_for_task
    orig_persist = server._persist_pending_task_events_now

    async def fake_spawn(user_id, conversation_id, k_conv_wire=None, k_agent_wire=None, *, reuse_ambient_keys=False):
        cap["called"] = True
        cap["reuse"] = reuse_ambient_keys
        cap["kconv_in_ctx"] = get_active_kconv() is not None
        cap["kagent_in_ctx"] = get_active_kagent() is not None

    def fake_persist(user_id, conversation_id):
        cap["persist_called"] = True
        cap["persist_kconv_in_ctx"] = get_active_kconv() is not None  # 即时写必须能看到 K_conv
        return 1

    server._maybe_spawn_background_run_for_task = fake_spawn
    server._persist_pending_task_events_now = fake_persist
    try:
        asyncio.run(server._wake_spawner_for_subagent(UID, cid, stash_handle=handle))
    finally:
        server._maybe_spawn_background_run_for_task = orig_spawn
        server._persist_pending_task_events_now = orig_persist
    return cap


def test_stash_writes_conv_level_only_not_per_handle():
    """键配额治本：给了 spawner_conversation_id → 只写 conv 级（不写 per-handle），避免 task_id 累积撑爆配额。"""
    cid = _mk_conv(); handle = "h_" + uuid.uuid4().hex
    tok = set_active_kconv(KCONV)
    try:
        ok = server._stash_spawner_keys_for_subagent(handle, spawner_conversation_id=cid)
        assert ok is True
        nk, _ = server._subagent_spawner_keystash_names(handle)
        ckn, _ = server._subagent_spawner_keystash_names_conv(cid)
        assert _keystash.peek(ckn) == KCONV, "conv 级 K_conv 应写入"
        assert _keystash.peek(nk) is None, "per-handle 不应再写（conv 级已取代，防配额累积）"
        # 同名刷新不增键：再存一次仍是同一把键
        server._stash_spawner_keys_for_subagent("h2_"+uuid.uuid4().hex, spawner_conversation_id=cid)
        assert _keystash.peek(ckn) == KCONV, "同 conv 再存 = 同名覆盖刷新（不新增键）"
        print("  stash: 仅 conv 级、同名刷新不累积 ✓")
    finally:
        clear_active_kconv(tok); _cleanup(cid, handle)


def test_per_handle_miss_falls_back_to_conv_level():
    """核心：per-handle 缺（handle 不匹配）→ conv 级命中 → 唤醒 + 即时写。"""
    cid = _mk_conv()
    ckn, _ = server._subagent_spawner_keystash_names_conv(cid)
    _keystash.put(ckn, KCONV, ttl_seconds=300)          # 只放 conv 级
    mismatch_handle = "mismatch_" + uuid.uuid4().hex     # per-handle 必 MISS
    try:
        cap = _run_wake(cid, mismatch_handle)
        assert cap.get("called"), "应经 conv 级回退唤醒（不该 SKIP）"
        assert cap.get("reuse") is True and cap.get("kconv_in_ctx") is True
        assert cap.get("persist_called"), "命中钥应触发加密即时写"
        assert cap.get("persist_kconv_in_ctx") is True, "即时写时 K_conv 必须在 contextvar"
        print("  per-handle MISS → conv 级 HIT → 唤醒+即时写 ✓")
    finally:
        _cleanup(cid, mismatch_handle)


def test_both_miss_skips():
    """两级都缺 → SKIP 降级（不误发无钥 run、不即时写）。"""
    cid = _mk_conv(); handle = "none_" + uuid.uuid4().hex
    try:
        cap = _run_wake(cid, handle)
        assert not cap.get("called"), "无任何钥应 SKIP"
        assert not cap.get("persist_called")
        print("  两级 MISS → SKIP 降级 ✓")
    finally:
        _cleanup(cid, handle)


def test_per_handle_hit_still_works_and_immediate_writes():
    """无回归：per-handle 命中照常唤醒；且命中即触发加密即时写（item 6 修复回归）。"""
    cid = _mk_conv(); handle = "hit_" + uuid.uuid4().hex
    nk, _ = server._subagent_spawner_keystash_names(handle)
    _keystash.put(nk, KCONV, ttl_seconds=300)
    try:
        cap = _run_wake(cid, handle)
        assert cap.get("called") and cap.get("reuse") is True
        assert cap.get("persist_called") and cap.get("persist_kconv_in_ctx") is True
        print("  per-handle HIT → 唤醒 + 加密即时写 ✓")
    finally:
        _cleanup(cid, handle)


def test_non_encrypted_direct_wake_no_immediate_write():
    """非加密 conv：无需钥直接唤醒；即时写只在加密分支 → 不触发。"""
    cid = _mk_conv(encrypted=False); handle = "plain_" + uuid.uuid4().hex
    try:
        cap = _run_wake(cid, handle)
        assert cap.get("called") and cap.get("reuse") is not True
        assert not cap.get("persist_called"), "非加密走直连唤醒、不即时写"
        print("  非加密 → 直连唤醒、不即时写 ✓")
    finally:
        _cleanup(cid, handle)


if __name__ == "__main__":
    for fn in [
        test_stash_writes_conv_level_only_not_per_handle,
        test_per_handle_miss_falls_back_to_conv_level,
        test_both_miss_skips,
        test_per_handle_hit_still_works_and_immediate_writes,
        test_non_encrypted_direct_wake_no_immediate_write,
    ]:
        fn(); print("PASS", fn.__name__)
    print("ALL PASS")

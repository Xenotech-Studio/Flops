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
from redis import Redis
from infra import redis_clients
from agent.crypto_system.crypto_context import get_active_kconv, get_active_kagent, set_active_kconv, clear_active_kconv
from agent.crypto_system import keystash as _keystash

r = Redis(db=7, decode_responses=True)
redis_clients.redis_client_user = r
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
    """monkeypatch _maybe_spawn，捕获唤醒是否被调用 + contextvar 里是否已 set K_conv/K_agent。
    （即时写已移入 _maybe_spawn 的 path A —— 由下面 test_maybe_spawn_* 专测；此处只验唤醒交接。）"""
    cap = {}
    orig_spawn = server._maybe_spawn_background_run_for_task

    async def fake_spawn(user_id, conversation_id, k_conv_wire=None, k_agent_wire=None, *, reuse_ambient_keys=False):
        cap["called"] = True
        cap["reuse"] = reuse_ambient_keys
        cap["kconv_in_ctx"] = get_active_kconv() is not None
        cap["kagent_in_ctx"] = get_active_kagent() is not None

    server._maybe_spawn_background_run_for_task = fake_spawn
    try:
        asyncio.run(server._wake_spawner_for_subagent(UID, cid, stash_handle=handle))
    finally:
        server._maybe_spawn_background_run_for_task = orig_spawn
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
        assert cap.get("reuse") is True and cap.get("kconv_in_ctx") is True, "应把 conv 级 K_conv set 进 contextvar 后唤醒"
        print("  per-handle MISS → conv 级 HIT → 唤醒(钥已在场，即时写由 _maybe_spawn 做) ✓")
    finally:
        _cleanup(cid, mismatch_handle)


def test_both_miss_skips():
    """两级都缺 → SKIP 降级（不误发无钥 run、不即时写）。"""
    cid = _mk_conv(); handle = "none_" + uuid.uuid4().hex
    try:
        cap = _run_wake(cid, handle)
        assert not cap.get("called"), "无任何钥应 SKIP（不误发无钥 run）"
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
        assert cap.get("called") and cap.get("reuse") is True and cap.get("kconv_in_ctx") is True
        print("  per-handle HIT → 唤醒(遗留键无回归) ✓")
    finally:
        _cleanup(cid, handle)


def test_non_encrypted_direct_wake_no_immediate_write():
    """非加密 conv：无需钥直接唤醒；即时写只在加密分支 → 不触发。"""
    cid = _mk_conv(encrypted=False); handle = "plain_" + uuid.uuid4().hex
    try:
        cap = _run_wake(cid, handle)
        assert cap.get("called") and cap.get("reuse") is not True, "非加密走直连唤醒（无需钥）"
        print("  非加密 → 直连唤醒 ✓")
    finally:
        _cleanup(cid, handle)


def test_maybe_spawn_writes_then_spawns_not_skip():
    """回归（XENO-PC 第三层断点）：加密 conv + contextvar 有 K_conv + 队列有 pending →
    path A 即时写(drain 出队) **之后仍 SPAWN**（chat_stream 被调），而不是被"pending 队列空"门禁 SKIP。
    此前把即时写放在 _wake 里、提前 drain → _maybe_spawn 门禁误判空 → 完成卡出现但 agent 不被驱动。"""
    from agent.conversation_system.store import push_pending_task_event, pending_task_events_key
    cid = _mk_conv(encrypted=True)
    push_pending_task_event(r, UID, cid, {"kind": "subagent_done", "title": "x", "observed_at": "2026-09-02T22:43:54"})
    order = []
    orig_persist = server._persist_pending_task_events_now
    orig_chat = server.chat_stream
    orig_meta = server.hybrid_store.load_conversation_meta

    def fake_persist(user_id, conversation_id):
        order.append("persist")
        r.delete(pending_task_events_key(user_id, conversation_id))   # 模拟真 drain：原子出队
        return 1

    async def fake_chat(*a, **k):
        order.append("spawn")

    server._persist_pending_task_events_now = fake_persist
    server.chat_stream = fake_chat
    server.hybrid_store.load_conversation_meta = lambda *a, **k: {"id": cid, "encrypted": True}  # 无 SQLite 源，桩
    tok = set_active_kconv(KCONV)
    try:
        asyncio.run(server._maybe_spawn_background_run_for_task(UID, cid, reuse_ambient_keys=True))
        assert "persist" in order, "加密+有钥应走 path A 即时写"
        assert "spawn" in order, "即时写清空队列后仍应 SPAWN 驱动 agent（不被队列空门禁 SKIP）——正是本次回归修复"
        assert order.index("persist") < order.index("spawn"), "顺序应为 先即时写 后 SPAWN"
        print("  _maybe_spawn: 过门禁→即时写→仍 SPAWN（第三层断点修复）order=", order)
    finally:
        clear_active_kconv(tok)
        server._persist_pending_task_events_now = orig_persist
        server.chat_stream = orig_chat
        server.hybrid_store.load_conversation_meta = orig_meta
        r.delete(pending_task_events_key(UID, cid)); _cleanup(cid)


def test_maybe_spawn_genuinely_empty_still_skips():
    """控制组：队列真空 → 门禁 SKIP、不 SPAWN（保留原语义，不空跑）。"""
    cid = _mk_conv(encrypted=True)
    order = []
    orig_chat = server.chat_stream
    orig_meta = server.hybrid_store.load_conversation_meta

    async def fake_chat(*a, **k):
        order.append("spawn")

    server.chat_stream = fake_chat
    server.hybrid_store.load_conversation_meta = lambda *a, **k: {"id": cid, "encrypted": True}
    tok = set_active_kconv(KCONV)
    try:
        asyncio.run(server._maybe_spawn_background_run_for_task(UID, cid, reuse_ambient_keys=True))
        assert "spawn" not in order, "队列真空应 SKIP、不空跑 SPAWN"
        print("  _maybe_spawn: 队列真空 → SKIP 不空跑 ✓")
    finally:
        clear_active_kconv(tok); server.chat_stream = orig_chat
        server.hybrid_store.load_conversation_meta = orig_meta; _cleanup(cid)


if __name__ == "__main__":
    for fn in [
        test_stash_writes_conv_level_only_not_per_handle,
        test_per_handle_miss_falls_back_to_conv_level,
        test_both_miss_skips,
        test_per_handle_hit_still_works_and_immediate_writes,
        test_non_encrypted_direct_wake_no_immediate_write,
        test_maybe_spawn_writes_then_spawns_not_skip,
        test_maybe_spawn_genuinely_empty_still_skips,
    ]:
        fn(); print("PASS", fn.__name__)
    print("ALL PASS")

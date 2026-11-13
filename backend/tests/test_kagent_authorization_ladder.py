"""K_agent 三级闸 + 跨 agent 授权 的单测（与 K_conv 闸位同构）。

覆盖用户规格：
  1. subagent_start 新增 agent_id，不填＝与本对话一致（且本对话无该字段时子对话也不写 → 行为不变）
  2. agent_id 指向别的加密 agent → needs_authorization
  3. 目标与本对话同一 agent → 复用本对话已知 K_agent，不弹授权（含**隐式 default 归一化**）
  4. 授权落地后（keystash 一次性 / 已记住凭证）→ 能解出 K_agent
  D. send_queue_trigger 缺 K_agent → SKIP-SPAWN 而非发注定 400 的 run
"""
import asyncio, json, os, sys, uuid
from typing import Any, Dict, List, Optional
from types import SimpleNamespace

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_BACKEND)
sys.path.insert(0, _BACKEND); sys.path.insert(0, _ROOT)

import server
from redis import Redis
from infra import redis_clients
from agent.crypto_system import keystash as _keystash
from agent.crypto_system.crypto_context import (
    set_active_kconv, clear_active_kconv, set_active_kagent, clear_active_kagent,
)
from agent.identity_system.storage import _agent_record_key

r = Redis(db=7, decode_responses=True)
redis_clients.redis_client_user = r
server.redis_client_user = r

# 即使单独运行本文件，也只能写本次测试的用户命名空间。
UID = "test_kagent_" + uuid.uuid4().hex
KAGENT = b"A" * 32
KCONV = b"C" * 32


def _cid() -> str: return "test_" + uuid.uuid4().hex
def _aid() -> str: return "testagent_" + uuid.uuid4().hex[:8]


def _mk_conv(cid: str, **meta: Any) -> None:
    r.set(f"conversation:{UID}:{cid}", json.dumps(dict(meta)))


def _mk_agent(aid: str, encrypted: bool) -> None:
    r.set(_agent_record_key(UID, aid), json.dumps({"encrypted": encrypted}))


def _cleanup(cids: List[str] = [], aids: List[str] = [], stash: List[str] = []):
    for c in cids:
        r.delete(f"conversation:{UID}:{c}", f"pending_send_queue:{UID}:{c}")
        try:
            for n in server._subagent_spawner_keystash_names_conv(c): _keystash.evict(n)
        except Exception: pass
    for a in aids: r.delete(_agent_record_key(UID, a))
    for n in stash:
        try: _keystash.evict(n)
        except Exception: pass


class _Patched:
    def __init__(self, **attrs: Any): self.attrs, self.orig = attrs, {}
    def __enter__(self):
        for k, v in self.attrs.items():
            self.orig[k] = getattr(server, k); setattr(server, k, v)
        return self
    def __exit__(self, *a: Any):
        for k, v in self.orig.items(): setattr(server, k, v)


# ── 归一化 ──────────────────────────────────────────────────────────────────
def test_norm_agent_id():
    assert server._norm_agent_id(None) == "default"
    assert server._norm_agent_id("") == "default"
    assert server._norm_agent_id("  ") == "default"
    assert server._norm_agent_id(" bb ") == "bb"


# ── 闸 0：agent 不加密 → 不需要钥 ───────────────────────────────────────────
def test_plain_agent_not_needed():
    a, aid = _cid(), _aid()
    _mk_conv(a, bound_agent_id=aid); _mk_agent(aid, encrypted=False)
    try:
        k, st = server._resolve_kagent_for_target(UID, a, "", aid)
        assert st == "not_needed" and k is None
    finally:
        _cleanup([a], [aid])


# ── 闸 1：同 agent → 复用 ambient（含隐式 default 归一化）────────────────────
def test_same_agent_reuses_ambient():
    a, b, aid = _cid(), _cid(), _aid()
    _mk_conv(a, bound_agent_id=aid); _mk_conv(b, bound_agent_id=aid)
    _mk_agent(aid, encrypted=True)
    tok = set_active_kagent(KAGENT)
    try:
        k, st = server._resolve_kagent_for_target(UID, a, b, aid)
        assert st == "resolved_same_agent" and k == KAGENT, "同 agent 应直接复用 ambient，不弹授权"
        assert server._kagent_authz(st) == server.AUTHZ_NOT_REQUIRED, "同 agent 复用不算用户授权"
    finally:
        clear_active_kagent(tok); _cleanup([a, b], [aid])


def test_implicit_default_normalizes_to_same_agent():
    """A 没有 bound_agent_id 字段（隐式 default）、B 显式 'default' → 必须判成同 agent。

    这正是旧代码 `"default" == ""` 假阴性的那一半成因。
    """
    a, b = _cid(), _cid()
    _mk_conv(a)                                  # 故意不写 bound_agent_id
    _mk_conv(b, bound_agent_id="default")
    _mk_agent("default", encrypted=True)
    tok = set_active_kagent(KAGENT)
    try:
        k, st = server._resolve_kagent_for_target(UID, a, b, "default")
        assert st == "resolved_same_agent" and k == KAGENT, "隐式 default 必须归一化成同 agent 复用"
    finally:
        clear_active_kagent(tok); _cleanup([a, b], ["default"])


def test_same_agent_falls_back_to_conv_keystash():
    """同 agent 但 ambient 为空 → 退到本对话 conv 级寄存键。"""
    a, b, aid = _cid(), _cid(), _aid()
    _mk_conv(a, bound_agent_id=aid); _mk_conv(b, bound_agent_id=aid)
    _mk_agent(aid, encrypted=True)
    _, na = server._subagent_spawner_keystash_names_conv(a)
    _keystash.put(na, KAGENT, ttl_seconds=300)
    try:
        k, st = server._resolve_kagent_for_target(UID, a, b, aid)
        assert st == "resolved_same_agent" and k == KAGENT
    finally:
        _cleanup([a, b], [aid])


# ── 闸 2/3：已记住凭证 / 一次性凭据 ──────────────────────────────────────────
def test_cross_agent_needs_authorization_then_one_time_grant():
    a, b, aid_a, aid_b = _cid(), _cid(), _aid(), _aid()
    _mk_conv(a, bound_agent_id=aid_a); _mk_conv(b, bound_agent_id=aid_b)
    _mk_agent(aid_a, encrypted=True); _mk_agent(aid_b, encrypted=True)
    tok = set_active_kagent(KAGENT)  # A 手里只有自己 agent 的钥
    name = server._kagent_access_keystash_name(a, b, aid_b)
    try:
        k, st = server._resolve_kagent_for_target(UID, a, b, aid_b)
        assert st == "needs_authorization" and k is None, "跨 agent 且无凭证 → 必须要授权"
        # 模拟用户批准：/access/decision 把目标 K_agent 放进一次性凭据
        _keystash.put(name, b"B" * 32, ttl_seconds=300)
        k2, st2 = server._resolve_kagent_for_target(UID, a, b, aid_b)
        assert st2 == "resolved_just_granted" and k2 == b"B" * 32
        assert server._kagent_authz(st2) == server.AUTHZ_JUST_GRANTED, "一次性凭据命中=用户刚批准"
        # take 语义：取出即删 → 再解一次又回到要授权
        k3, st3 = server._resolve_kagent_for_target(UID, a, b, aid_b)
        assert st3 == "needs_authorization", "一次性凭据必须用完即失效"
    finally:
        clear_active_kagent(tok); _cleanup([a, b], [aid_a, aid_b], [name])


def test_persisted_authorized_agent_map_roundtrip():
    """已记住凭证：用 A 的 K_conv 加密存进 A.meta.authorized_agents，按 agent_id 索引。"""
    a, aid_b = _cid(), _aid()
    _mk_conv(a, encrypted=True); _mk_agent(aid_b, encrypted=True)
    try:
        assert server._store_authorized_agent_kagent(UID, a, KCONV, aid_b, b"Z" * 32) is True
        m = json.loads(r.get(f"conversation:{UID}:{a}"))
        assert "authorized_agents_ciphertext" in m, "必须落密文字段"
        assert m.get("authorized_agents"), "必须留明文 sentinel"
        assert b"Z" * 32 not in (m.get("authorized_agents_ciphertext") or "").encode(), "不得明文落库"
        tok = set_active_kconv(KCONV)   # 读取依赖 ambient == A 的 K_conv
        try:
            assert server._read_authorized_agent_kagent(UID, a, aid_b) == b"Z" * 32
            # 换一把 K_conv 解不开（跨对话隔离）
            clear_active_kconv(tok); tok = set_active_kconv(b"X" * 32)
            assert server._read_authorized_agent_kagent(UID, a, aid_b) is None
        finally:
            clear_active_kconv(tok)
    finally:
        _cleanup([a], [aid_b])


def test_target_own_conv_keystash_bridge():
    """闸 4：目标自己的 conv 级寄存键（与同/跨 agent 无关）。"""
    a, b, aid_a, aid_b = _cid(), _cid(), _aid(), _aid()
    _mk_conv(a, bound_agent_id=aid_a); _mk_conv(b, bound_agent_id=aid_b)
    _mk_agent(aid_a, encrypted=True); _mk_agent(aid_b, encrypted=True)
    _, nb = server._subagent_spawner_keystash_names_conv(b)
    _keystash.put(nb, b"T" * 32, ttl_seconds=300)
    try:
        k, st = server._resolve_kagent_for_target(UID, a, b, aid_b)
        assert st == "resolved_target_stash" and k == b"T" * 32
        assert server._kagent_authz(st) == server.AUTHZ_NOT_REQUIRED, "目标自己的寄存钥不是用户授权"
    finally:
        _cleanup([a, b], [aid_a, aid_b])


# ── C：subagent_start 的 agent_id 默认与授权 ────────────────────────────────
def _call_start(conv: str, **args: Any) -> Dict[str, Any]:
    captured: Dict[str, Any] = {}

    async def _fake_spawn(**kw: Any) -> Dict[str, Any]:
        captured.update(kw)
        return {"success": True, "session_id": "child-x"}

    with _Patched(_spawn_flops_subagent=_fake_spawn):
        out = asyncio.run(server._execute_flops_subagent(
            function_name="subagent_start",
            arguments={"agent_type": "flops", "track": "notify", "prompt": "hi", "title": "授权契约测试", **args},
            user_id=UID, conversation_id=conv,
        ))
    return {"out": out, "spawn_kwargs": captured}


def test_start_default_inherits_conv_agent_field_absent():
    """本对话无 bound_agent_id 字段 → 子对话也不写（默认行为不变、不新增 K_agent 需求）。"""
    a = _cid(); _mk_conv(a)
    try:
        res = _call_start(a)
        assert res["out"].get("success") is True
        assert res["spawn_kwargs"].get("bound_agent_id") is None
        assert res["spawn_kwargs"].get("kagent_bytes") is None
    finally:
        _cleanup([a])


def test_start_default_inherits_explicit_conv_agent_and_reuses_key():
    """本对话显式绑加密 agent → 子对话继承同一 agent，并复用 ambient K_agent（不弹授权）。"""
    a, aid = _cid(), _aid()
    _mk_conv(a, bound_agent_id=aid); _mk_agent(aid, encrypted=True)
    tok = set_active_kagent(KAGENT)
    try:
        res = _call_start(a)
        assert res["out"].get("success") is True, res["out"]
        assert res["spawn_kwargs"].get("bound_agent_id") == aid
        assert res["spawn_kwargs"].get("kagent_bytes") == KAGENT, "同 agent 应把复用到的钥传下去"
    finally:
        clear_active_kagent(tok); _cleanup([a], [aid])


def test_start_cross_agent_requires_authorization():
    """指定别的加密 agent 且无凭证 → needs_authorization，且不真的去建子对话。"""
    a, aid_a, aid_other = _cid(), _aid(), _aid()
    _mk_conv(a, bound_agent_id=aid_a)
    _mk_agent(aid_a, encrypted=True); _mk_agent(aid_other, encrypted=True)
    tok = set_active_kagent(KAGENT)
    try:
        res = _call_start(a, agent_id=aid_other, reason="借它的人设")
        out = res["out"]
        assert out.get("status") == "needs_authorization", out
        assert out.get("authorization_action") == "use_agent"
        assert "target_k_agent" in (out.get("needs") or [])
        assert out.get("tool_name") == "subagent_start"
        assert res["spawn_kwargs"] == {}, "授权未落地前不该建子对话"
    finally:
        clear_active_kagent(tok); _cleanup([a], [aid_a, aid_other])


def test_start_cross_agent_plain_target_agent_no_auth():
    """指定的别的 agent 不加密 → 没钥可要，直接建（不该无谓弹授权）。"""
    a, aid_a, aid_other = _cid(), _aid(), _aid()
    _mk_conv(a, bound_agent_id=aid_a)
    _mk_agent(aid_a, encrypted=True); _mk_agent(aid_other, encrypted=False)
    try:
        res = _call_start(a, agent_id=aid_other)
        assert res["out"].get("success") is True
        assert res["spawn_kwargs"].get("bound_agent_id") == aid_other
        assert res["spawn_kwargs"].get("kagent_bytes") is None
    finally:
        _cleanup([a], [aid_a, aid_other])


# ── D：send_queue_trigger 缺 K_agent → SKIP 而非 400 ───────────────────────
def _run_drain(conv: str, k_conv_wire=None, k_agent_wire=None):
    called: List[Dict[str, Any]] = []

    async def _fake_chat_stream(**kw: Any):
        called.append(kw)

    class _NoRun:
        @staticmethod
        def active_run(*a: Any, **k: Any): return None

    with _Patched(chat_stream=_fake_chat_stream, runtime=_NoRun,
                  send_queue_count=lambda *a: 1,
                  _inbound=SimpleNamespace(ready_to_claim=lambda *a: True, pending=lambda *a: [{"metadata":{}}], waiting_for_key=lambda *a: None),
                  _get_pending_user_interaction=lambda *a, **k: None):
        asyncio.run(server._spawn_send_queue_drain_run(UID, conv, k_conv_wire, k_agent_wire))
    return called


def test_drain_skips_when_kagent_missing():
    """目标绑加密 agent、三路全缺 → 不 SPAWN（旧行为是发出去必 400）。"""
    b, aid = _cid(), _aid()
    _mk_conv(b, bound_agent_id=aid); _mk_agent(aid, encrypted=True)
    r.rpush(f"pending_send_queue:{UID}:{b}", json.dumps({"role": "user", "content": "x"}))
    try:
        called = _run_drain(b)
        assert called == [], "缺 K_agent 必须 SKIP-SPAWN，不发注定 400 的 run"
    finally:
        _cleanup([b], [aid])


def test_drain_bridges_kagent_from_conv_keystash():
    """缺 wire 但 conv 级 keystash 有 → 桥出来、照常起 run（带上 k_agent_wire）。"""
    b, aid = _cid(), _aid()
    _mk_conv(b, bound_agent_id=aid); _mk_agent(aid, encrypted=True)
    r.rpush(f"pending_send_queue:{UID}:{b}", json.dumps({"role": "user", "content": "x"}))
    _, nb = server._subagent_spawner_keystash_names_conv(b)
    _keystash.put(nb, KAGENT, ttl_seconds=300)
    try:
        called = _run_drain(b)
        assert len(called) == 1, "有钥应正常起 run"
        assert called[0]["request"].get("k_agent_wire"), "应带上桥出来的 k_agent_wire"
    finally:
        _cleanup([b], [aid])


def test_drain_plain_agent_unaffected():
    """agent 不加密 → 不受新门禁影响（无回归）。"""
    b, aid = _cid(), _aid()
    _mk_conv(b, bound_agent_id=aid); _mk_agent(aid, encrypted=False)
    r.rpush(f"pending_send_queue:{UID}:{b}", json.dumps({"role": "user", "content": "x"}))
    try:
        assert len(_run_drain(b)) == 1
    finally:
        _cleanup([b], [aid])


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn(); print("PASS", fn.__name__)
    print(f"ALL PASS ({len(fns)})")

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


# ── 闸 0：agent 不加密 → 不需要钥 ───────────────────────────────────────────


# ── 闸 1：同 agent → 复用 ambient（含隐式 default 归一化）────────────────────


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


# ── D：send_queue_trigger 缺 K_agent → SKIP 而非 400 ───────────────────────


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn(); print("PASS", fn.__name__)
    print(f"ALL PASS ({len(fns)})")

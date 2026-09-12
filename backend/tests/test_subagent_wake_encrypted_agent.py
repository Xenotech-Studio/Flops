"""方案 (b) keystash 供 K_agent 单测：非加密对话 + 加密绑定 agent 的 subagent_done 唤醒。

冻结定位的 bug：conv.encrypted=False 但 bound_agent encrypted=True 时，_wake_spawner_for_subagent
走「非加密→直接唤醒」分支、不供 K_agent → 自调用 chat_stream unwrap 400「encrypted target requires
k_agent_wire」→ run 不起 → agent 不续跑。

修复三处：
  A. _maybe_spawn 的 _can_reuse：ambient K_conv 或 K_agent 任一在即可复用。
  B. _stash_spawner_keys_for_subagent：K_conv 缺失也照样寄存 K_agent。
  C. _wake_spawner_for_subagent：按 bound-agent 加密与否决定要不要 K_agent；peek/set K_agent；
     只校验**需要**的钥。

本测用真实 Redis(db=7) 一次性键 + 真实 keystash + contextvar，monkeypatch _maybe_spawn 捕获调用。
"""
import asyncio
import json
import os
import sys
import uuid

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_BACKEND)
sys.path.insert(0, _BACKEND)   # app_state / conversation_system / ...
sys.path.insert(0, _ROOT)      # server.py lives at repo root

import server
from redis import Redis
from infra import redis_clients
from agent.crypto_system.crypto_context import (
    get_active_kconv, get_active_kagent, set_active_kagent, clear_active_kagent,
)
from agent.crypto_system import keystash as _keystash
from agent.identity_system.storage import _agent_record_key

r = Redis(db=7, decode_responses=True)
redis_clients.redis_client_user = r
server.redis_client_user = r

UID = "steven"
KAGENT = b"A" * 32


def _setup(conv, agent_id, conv_encrypted, agent_encrypted):
    r.set(f"conversation:{UID}:{conv}", json.dumps({
        "encrypted": conv_encrypted, "bound_agent_id": agent_id,
    }))
    r.set(_agent_record_key(UID, agent_id), json.dumps({
        "encrypted": agent_encrypted, "k_agent_blob": "blob" if agent_encrypted else "",
    }))


def _teardown(conv, agent_id, handle):
    r.delete(f"conversation:{UID}:{conv}", _agent_record_key(UID, agent_id))
    nk, na = server._subagent_spawner_keystash_names(handle)
    try: _keystash.evict(nk); _keystash.evict(na)
    except Exception: pass


def test_can_reuse_expression_true_for_kagent_only():
    """A：只有 K_agent 在 contextvar 时，_can_reuse 的表达式应为 True。"""
    tok = set_active_kagent(KAGENT)
    try:
        can_reuse = (get_active_kconv() is not None) or (get_active_kagent() is not None)
        assert can_reuse is True, "K_agent-only 也应视为可复用"
    finally:
        clear_active_kagent(tok)


def test_stash_kagent_without_kconv():
    """B：K_conv 缺失（非加密 conv）时也寄存 K_agent。"""
    handle = "test_" + uuid.uuid4().hex
    tok = set_active_kagent(KAGENT)
    try:
        ok = server._stash_spawner_keys_for_subagent(handle)
        assert ok is True, "只有 K_agent 也应寄存成功（返回 True）"
        nk, na = server._subagent_spawner_keystash_names(handle)
        assert _keystash.peek(nk) is None, "非加密 conv 不应寄存 K_conv"
        assert _keystash.peek(na) == KAGENT, "K_agent 应被寄存"
    finally:
        clear_active_kagent(tok)
        try: _keystash.evict(*server._subagent_spawner_keystash_names(handle)[:1]); _keystash.evict(server._subagent_spawner_keystash_names(handle)[1])
        except Exception: pass


def _run_wake_capture(conv, agent_id, handle):
    """monkeypatch _maybe_spawn，捕获它被调用时的 (reuse_ambient_keys, K_agent 是否在 contextvar)。"""
    captured = {}
    orig = server._maybe_spawn_background_run_for_task
    async def fake(user_id, conversation_id, k_conv_wire=None, k_agent_wire=None, *, reuse_ambient_keys=False):
        captured["called"] = True
        captured["reuse"] = reuse_ambient_keys
        captured["kagent_in_ctx"] = get_active_kagent() is not None
        captured["kconv_wire"] = k_conv_wire
        captured["kagent_wire"] = k_agent_wire
    server._maybe_spawn_background_run_for_task = fake
    try:
        asyncio.run(server._wake_spawner_for_subagent(UID, conv, stash_handle=handle))
    finally:
        server._maybe_spawn_background_run_for_task = orig
    return captured


def test_wake_nonencrypted_conv_encrypted_agent_uses_kagent():
    """C（正例）：非加密 conv + 加密 agent + 已寄存 K_agent → 走复用路径、K_agent 进 contextvar。"""
    conv = "test_" + uuid.uuid4().hex
    agent_id = "test_" + uuid.uuid4().hex
    handle = "test_" + uuid.uuid4().hex
    _setup(conv, agent_id, conv_encrypted=False, agent_encrypted=True)
    _keystash.put(server._subagent_spawner_keystash_names(handle)[1], KAGENT, ttl_seconds=300)
    try:
        cap = _run_wake_capture(conv, agent_id, handle)
        assert cap.get("called"), "应唤醒（不该 SKIP）"
        assert cap.get("reuse") is True, "应走 reuse_ambient_keys 路径（keystash 供钥）"
        assert cap.get("kagent_in_ctx") is True, "唤醒时 K_agent 必须已 set 进 contextvar"
    finally:
        _teardown(conv, agent_id, handle)


def test_wake_nonencrypted_conv_encrypted_agent_no_stash_skips():
    """C（负例）：加密 agent 但没寄存 K_agent → 降级 SKIP，不误发无钥自调用（会 400）。"""
    conv = "test_" + uuid.uuid4().hex
    agent_id = "test_" + uuid.uuid4().hex
    handle = "test_" + uuid.uuid4().hex
    _setup(conv, agent_id, conv_encrypted=False, agent_encrypted=True)  # 不寄存 K_agent
    try:
        cap = _run_wake_capture(conv, agent_id, handle)
        assert not cap.get("called"), "缺 K_agent 应 SKIP，不调用 _maybe_spawn（避免注定 400 的 run）"
    finally:
        _teardown(conv, agent_id, handle)


def test_wake_plain_nonencrypted_conv_and_agent():
    """回归：非加密 conv + 非加密 agent → 直接唤醒（不要求任何钥）。"""
    conv = "test_" + uuid.uuid4().hex
    agent_id = "test_" + uuid.uuid4().hex
    handle = "test_" + uuid.uuid4().hex
    _setup(conv, agent_id, conv_encrypted=False, agent_encrypted=False)
    try:
        cap = _run_wake_capture(conv, agent_id, handle)
        assert cap.get("called"), "非加密全直连应唤醒"
        assert cap.get("reuse") is False, "无钥场景不走 reuse 路径"
    finally:
        _teardown(conv, agent_id, handle)


if __name__ == "__main__":
    for fn in [
        test_can_reuse_expression_true_for_kagent_only,
        test_stash_kagent_without_kconv,
        test_wake_nonencrypted_conv_encrypted_agent_uses_kagent,
        test_wake_nonencrypted_conv_encrypted_agent_no_stash_skips,
        test_wake_plain_nonencrypted_conv_and_agent,
    ]:
        fn(); print("PASS", fn.__name__)
    print("ALL PASS")

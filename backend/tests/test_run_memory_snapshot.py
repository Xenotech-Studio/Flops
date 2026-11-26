"""同一 run 内自动注入记忆段定格：比较真实 runner 建出的最终请求 system 里的记忆段。

全部走 conftest 的临时 Redis；LLM 不被调用（只建请求 kwargs，不发）。
"""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
import redis

from agent.conversation_system import flops_runner, run_memory_snapshot
from agent.identity_system import storage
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
    windows = {"wide": 1_000_000, "narrow": 32_000}
    monkeypatch.setattr(flops_runner, "model_max_input_tokens_for", lambda mid: windows.get(mid or "", 200_000))
    run_memory_snapshot._parked.clear()
    uid, aid = "memsnap-" + uuid4().hex[:8], "default"
    storage.set_agentf_text(r, uid, f"{aid}/SOUL.md", "你是测试助手。")

    def put(long):
        storage.set_agentf_text(r, uid, f"{aid}/MEMORY.md", long)

    def runner(cid, run_id, *, internal_resume="", resume_interaction=False, marker_run="", model="wide"):
        obj = _mk_runner()
        meta = {"bound_agent_id": aid}
        if marker_run:
            meta["pending_user_interaction"] = {"run_id": marker_run, "kind": "sensitive_confirm"}
        obj.session = SimpleNamespace(meta=meta, owner_id=uid, session_id=cid,
                                      suspended_field="pending_user_interaction")
        obj.query = None
        obj.bound_agent = aid
        obj.user_id, obj.conversation_id = uid, cid
        obj.chat_run_id = run_id
        obj.run = SimpleNamespace(id=run_id)
        obj.request_id = "req-" + run_id
        obj.context = SimpleNamespace(internal_resume=bool(internal_resume), internal_resume_run_id=internal_resume,
                                      resume_user_interaction=resume_interaction)
        state = {"model": model}
        obj._run_model = lambda: state["model"]
        obj.model_for_user = model
        obj.available_tools = []
        obj._memory_snapshot = None
        obj._memory_snapshot_missing = ""
        obj._bind_memory_snapshot()

        async def project_messages():
            return [{"role": "user", "content": "hi"}]

        obj.project_messages = project_messages
        obj._state = state
        return obj

    yield SimpleNamespace(r=r, uid=uid, aid=aid, put=put, runner=runner)
    run_memory_snapshot._parked.clear()


def _step(runner):
    """一步：真实 system 建造 → 真实请求 kwargs；返回最终请求里的 system 文本。"""
    runner._step_system_content = asyncio.run(runner._build_system_prompt_content([], [], [], []))
    kw = asyncio.run(runner._build_completion_kw())
    sys0 = kw["messages"][0]
    assert sys0["role"] == "system"
    return sys0["content"]


def _mem(runner):
    return runner._memory_snapshot.text


def test_memory_section_is_frozen_across_steps_updates_and_narrow_window(env):
    env.put("旧记忆-ALPHA")
    a = env.runner("c1", "run1")
    s1 = _step(a)
    frozen = _mem(a)
    assert "旧记忆-ALPHA" in frozen and frozen in s1
    env.put("新记忆-BETA " + "长" * 25_000)         # 后台更新，且长到窄窗口必裁
    a._state["model"] = "narrow"                   # 本 run 内切到窄窗口模型
    s2 = _step(a)
    s3 = _step(a)                                  # 重试 / steer 重建请求
    for s in (s2, s3):
        assert frozen in s and "新记忆-BETA" not in s
    assert _mem(a) == frozen
    # 新 run（含 regenerate / continue）读最新版
    b = env.runner("c1", "run2", model="narrow")
    sb = _step(b)
    assert "新记忆-BETA" in sb and "旧记忆-ALPHA" not in sb


def test_empty_memory_is_frozen_too(env):
    a = env.runner("c1", "run1")
    _step(a)
    assert _mem(a) == ""
    env.put("后写入-GAMMA")
    assert "后写入-GAMMA" not in _step(a)
    assert _mem(a) == ""
    assert "后写入-GAMMA" in _step(env.runner("c1", "run2"))


def test_revocation_is_not_bypassed_by_the_cache(env):
    env.put("撤权前-DELTA")
    a = env.runner("c1", "run1")
    assert "撤权前-DELTA" in _step(a)
    env.r.delete(f"agent:{env.uid}:{env.aid}")     # agent 被删（人设读取会重建一个默认 record）
    s = _step(a)
    assert "撤权前-DELTA" not in s and _mem(a) == ""


def test_same_worker_interaction_resume_keeps_snapshot(env):
    env.put("挂起前-EPS")
    a = env.runner("c1", "run1")
    _step(a)
    asyncio.run(a.on_interaction_requested(SimpleNamespace(kind="sensitive_confirm", payload={}), None, 0))
    env.put("挂起后-ZETA")
    b = env.runner("c1", "run2", resume_interaction=True, marker_run="run1")
    s = _step(b)
    assert "挂起前-EPS" in s and "挂起后-ZETA" not in s
    assert run_memory_snapshot.take(env.uid, "c1", "run1") is None   # 一次性取走


def test_parked_snapshot_is_isolated_per_owner_conversation_run(env):
    env.put("隔离-ETA")
    a = env.runner("c1", "run1")
    _step(a)
    asyncio.run(a.on_interaction_requested(SimpleNamespace(kind="sensitive_confirm", payload={}), None, 0))
    for uid, cid, rid in (("other-user", "c1", "run1"), (env.uid, "c2", "run1"), (env.uid, "c1", "runX")):
        assert run_memory_snapshot.take(uid, cid, rid) is None
    # 别的会话起 run 不清本会话暂存；本会话新 run 且挂起标记已不指向它 → 清掉
    env.runner("c2", "run9")
    assert (env.uid, "c1", "run1") in run_memory_snapshot._parked
    env.runner("c1", "run10")
    assert (env.uid, "c1", "run1") not in run_memory_snapshot._parked


@pytest.mark.parametrize("kind", ["reload", "interaction"])
def test_resume_without_snapshot_fails_explicitly_instead_of_reading_latest(env, kind):
    env.put("最新-THETA")
    if kind == "reload":
        b = env.runner("c1", "run1", internal_resume="run1")
    else:
        b = env.runner("c1", "run2", resume_interaction=True, marker_run="run1")
    assert b._memory_snapshot_missing
    sys_text = asyncio.run(b._build_system_prompt_content([], [], [], []))
    assert "最新-THETA" not in sys_text                    # 预建/估算也不读新版
    b._step_system_content = sys_text
    with pytest.raises(flops_runner.PreflightError) as ei:
        asyncio.run(b._build_completion_kw())
    assert str(ei.value) == run_memory_snapshot.MISSING_SNAPSHOT_MESSAGE


def test_park_table_is_bounded(env):
    fm = run_memory_snapshot.FrozenMemory(run_memory_snapshot.MemoryAccess("a", True, "t", False, ""), "x")
    for i in range(run_memory_snapshot._PARK_MAX + 20):
        run_memory_snapshot.park("u", "c", f"r{i}", fm)
    assert len(run_memory_snapshot._parked) == run_memory_snapshot._PARK_MAX
    assert run_memory_snapshot.take("u", "c", "r0") is None


def test_kagent_change_or_binding_change_resets_instead_of_reusing(env):
    import json as _json
    from agent.crypto_system.crypto_context import clear_active_kagent, set_active_kagent

    env.put("钥匙前-IOTA")
    key = f"agent:{env.uid}:{env.aid}"
    rec = _json.loads(env.r.get(key))
    rec["encrypted"] = True                       # 只要访问前提里的加密标记；解密失败字段透传
    env.r.set(key, _json.dumps(rec, ensure_ascii=False))
    tok = set_active_kagent(b"k" * 32)
    try:
        a = env.runner("c1", "run1")
        _step(a)
        first = a._memory_snapshot
        assert _step(a) and a._memory_snapshot is first         # 同钥匙：复用
        clear_active_kagent()                                   # 钥匙不在了 = 授权前提变化
        _step(a)
        assert a._memory_snapshot is not first and a._memory_snapshot.access.key_digest == ""
    finally:
        clear_active_kagent(tok)
    # 绑定换 agent：新 agent 的前提与定格不符 → 不复用旧 agent 的记忆
    b = env.runner("c1", "run2")
    _step(b)
    b.session.meta["bound_agent_id"] = "other_agent"
    b.bound_agent = "other_agent"
    assert "钥匙前-IOTA" not in _step(b)

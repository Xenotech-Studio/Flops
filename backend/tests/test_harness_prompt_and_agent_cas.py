"""Regression tests for harness prompt quality improvements, pinned-preference
clipping protection, subagent schema deduplication, and atomic CAS agent storage.

All fixtures are strictly synthetic and run against the isolated test Redis/SQLite
environment installed by root conftest.py.
"""
from __future__ import annotations

import copy
import json
import os
from typing import Any, Dict, List

import pytest
import redis

from agent.crypto_system.crypto_context import clear_active_kagent, set_active_kagent
from agent.identity_system.crypto import encrypt_agent_record_for_storage
from agent.identity_system.storage import (
    AgentRecordConflictError,
    get_agent_memory_system_section_text,
    get_agent_profile,
    get_agentf_snapshot,
    get_agentf_text,
    set_agent_profile,
    set_agentf_text,
)
from agent.llm_system.prompts import (
    _LLM_RUNTIME_GLOSSARY,
    build_runtime_context_dict,
    clip_injection_middle,
    clip_memory_with_pinned_blocks,
    format_platform_rules,
    format_runtime_context,
    memory_injection_retrieval_hint,
)
from agent.tools import (
    DOMAIN_INFO,
    get_opened_package_prompts,
    get_tool_catalog_json,
    init_tool_registry,
)
from agent.tools.on_executor.meta import PACKAGES as ON_EXECUTOR_PACKAGES
from agent.tools.subagent.meta import PACKAGES as SUBAGENT_PACKAGES
from agent.tools.subagent.x_research_schema import BRIEFING as X_RESEARCH_BRIEFING
from agent.tools.subagent.x_research_schema import extend_schemas
from agent.tools.tool_defs import LOCAL_EXECUTOR_TOOLS


@pytest.fixture(scope="module", autouse=True)
def _ensure_tools_ready() -> None:
    if "/tools/subagent" not in DOMAIN_INFO:
        init_tool_registry()


# ── 1. Harness prompt quality, non-absolutism & outdated-reference fixes ─────


def test_glossary_and_legacy_paths_fixed() -> None:
    assert "local_claude_agent" not in _LLM_RUNTIME_GLOSSARY["executor.claude.agent"]
    assert "local_cursor_agent" not in _LLM_RUNTIME_GLOSSARY["executor.cursor.agent"]
    assert 'subagent_start(agent_type="claude")' in _LLM_RUNTIME_GLOSSARY["executor.claude.agent"]
    assert 'subagent_start(agent_type="cursor")' in _LLM_RUNTIME_GLOSSARY["executor.cursor.agent"]
    assert "executor.agy.agent" in _LLM_RUNTIME_GLOSSARY
    assert 'subagent_start(agent_type="agy")' in _LLM_RUNTIME_GLOSSARY["executor.agy.agent"]

    cu_pkg = next(p for p in ON_EXECUTOR_PACKAGES if p["path"] == "/tools/on_executor/computer_use")
    assert "/tools/on_executor/browser" not in cu_pkg["system_prompt"]
    assert "/tools/on_executor/cobrowser" in cu_pkg["system_prompt"]

    rt = build_runtime_context_dict(
        opened_tool_packages=["/tools/subagent", "/tools/on_executor/browser", "/tools/on_executor/terminal"],
        tool_catalog=get_tool_catalog_json(include_root=True, include_parameters=False),
        online_executors=[],
        session_default_device_id=None,
        executor_memory=None,
        executor_selection_policy={},
        glossary=_LLM_RUNTIME_GLOSSARY,
    )
    rendered = format_runtime_context(rt)
    assert "/tools/subagent" in rendered
    assert "/tools/on_executor/browser" not in rendered
    assert "/tools/on_executor/terminal" not in rendered


def test_core_platform_rules_balanced_delegation_discoverable_before_open() -> None:
    rules = format_platform_rules([], glossary=_LLM_RUNTIME_GLOSSARY)
    # Visible even before /tools/subagent is opened
    assert "/tools/subagent" in rules
    assert "不要过度委派" in rules
    assert "不要为纯对话强加工具动作" in rules
    assert "不做机械传话筒" in rules
    # Must NOT hardcode user-specific defaults into global harness rules
    assert "开发默认 AGY" not in rules
    assert "代码尤其前端是「脏活」" not in rules


def test_subagent_package_prompt_non_absolutist_and_natural_communication() -> None:
    prompt = get_opened_package_prompts(["/tools/subagent"])
    # Simple tasks not over-delegated
    assert "轻量状态查询" in prompt and "直接处理" in prompt
    # Natural communication without forced ticket templates
    assert "自然、直接、按任务组织的语言" in prompt
    assert "不要强行套固定标题、编号模板" in prompt
    assert "只补变化和缺口" in prompt
    # Allows sync / bounded wait when needed for immediate decision
    assert "允许使用 `sync` 或有界等待" in prompt
    assert "避免无目的高频轮询" in prompt
    # Disjoint parallelism + overlapping write coordination (not blanket single-writer per repo)
    assert "同仓不同文件/模块" in prompt and "并行派发" in prompt
    assert "重叠文件" in prompt and "串行协调" in prompt
    # Continue reuse & busy/unknown inspection
    assert "subagent_continue" in prompt
    assert "subagent_session_busy" in prompt
    assert "先用 `subagent_find_sessions` / `subagent_get_session` 核实" in prompt
    # User-specified agent type respected, no silent swap
    assert "不得擅自换人" in prompt
    # Risk-appropriate verification on real artifacts
    assert "回执不等同于已在目标环境生效" in prompt
    # Single-source Grok briefing remains in package prompt
    assert X_RESEARCH_BRIEFING in prompt
    assert SUBAGENT_PACKAGES[0]["path"] == "/tools/subagent"


# ── 2. Deduplicated tool schemas retain required independent-call contracts ──


def test_subagent_schemas_deduped_and_preserve_hard_contracts() -> None:
    tools = copy.deepcopy(
        [
            t
            for t in LOCAL_EXECUTOR_TOOLS
            if (t.get("function") or {}).get("name", "").startswith("subagent_")
        ]
    )
    extend_schemas(tools)
    by_name = {t["function"]["name"]: t["function"] for t in tools}

    assert set(by_name) >= {
        "subagent_start",
        "subagent_continue",
        "subagent_find_sessions",
        "subagent_get_session",
        "subagent_list_models",
        "subagent_stop",
    }

    # Full X_RESEARCH_BRIEFING is NOT repeated verbatim inside all 5 tool descriptions
    for name in ("subagent_start", "subagent_continue", "subagent_find_sessions", "subagent_get_session", "subagent_list_models"):
        fn = by_name[name]
        assert X_RESEARCH_BRIEFING not in fn["description"], f"full briefing duplicated in {name}"
        assert "grok" in fn["parameters"]["properties"]["agent_type"]["enum"]

    # Hard contracts stay intact for independent calls
    start_desc = by_name["subagent_start"]["description"]
    for token in ("title", "track", "notify", "sync", "image_urls", "authorization", "xAI BYOK", "message_id"):
        assert token in start_desc, f"missing {token} in subagent_start"
    assert "search_options" in by_name["subagent_start"]["parameters"]["properties"]

    cont_desc = by_name["subagent_continue"]["description"]
    for token in ("update_title", "track", "不继承上次", "steering", "authorization", "just_granted", "message_id", "xAI BYOK"):
        assert token in cont_desc, f"missing {token} in subagent_continue"
    assert "force" in by_name["subagent_continue"]["parameters"]["properties"]
    assert "search_options" in by_name["subagent_continue"]["parameters"]["properties"]


# ── 3. Small-window clipping protects stable preference blocks ───────────────


def test_pinned_preferences_preserved_under_small_window_clipping() -> None:
    head_noise = "头部项目流水：" + ("甲乙丙丁项目进展记录。" * 260) + "\n"
    pinned_pref = (
        "- 协作偏好（长期）：简单查询直接做，复杂任务先对齐边界再委派；汇报简洁明了。\n"
        "- **委派（直至改口）**：独立子任务可并行，重叠文件须协调；回调后核对实测结果。\n"
    )
    tail_noise = "尾部近期事实：" + ("戊己庚辛临时记录项。" * 260)
    full_text = head_noise + "\n" + pinned_pref + "\n" + tail_noise
    limit = 3200
    hint = memory_injection_retrieval_hint("synth_agent", "MEMORY.md")

    # Baseline blind middle clip drops the middle preference block
    blind = clip_injection_middle(full_text, limit, original_chars=len(full_text), retrieval_hint=hint)
    assert "简单查询直接做" not in blind
    assert "独立子任务可并行" not in blind

    # Pinned-aware clip rescues preference block within strict limit
    protected = clip_memory_with_pinned_blocks(full_text, limit, original_chars=len(full_text), retrieval_hint=hint)
    assert len(protected) <= limit
    assert "简单查询直接做" in protected
    assert "独立子任务可并行" in protected
    assert "memory_recall" in protected

    # Explicit <!-- flops:pin:start --> markers also protected
    marked = head_noise + "\n<!-- flops:pin:start -->\n核心约束：禁止擅自切换目标设备。\n<!-- flops:pin:end -->\n" + tail_noise
    protected_marked = clip_memory_with_pinned_blocks(marked, limit, original_chars=len(marked), retrieval_hint=hint)
    assert len(protected_marked) <= limit
    assert "禁止擅自切换目标设备" in protected_marked

    # Straddling preference block crossing head cut boundary MUST NOT lose its leading half
    straddle_head = "头部占位" * 350 + "\n"
    straddle_pref = "- 协作偏好（长期）：前半锚点STRADDLE_LEFT_OK；" + ("细节规则说明。" * 45) + "后半锚点STRADDLE_RIGHT_OK。\n"
    straddle_tail = "尾部占位" * 450
    straddle_doc = straddle_head + straddle_pref + straddle_tail
    straddle_out = clip_memory_with_pinned_blocks(straddle_doc, limit, original_chars=len(straddle_doc), retrieval_hint=hint)
    assert len(straddle_out) <= limit
    assert "STRADDLE_LEFT_OK" in straddle_out
    assert "STRADDLE_RIGHT_OK" in straddle_out

    # Unclipped text or text with no preference blocks stays identical to baseline
    short_text = "普通短记忆内容"
    assert clip_memory_with_pinned_blocks(short_text, limit, original_chars=len(short_text), retrieval_hint=hint) == short_text
    plain_long = head_noise + "\n普通中段事实记录。\n" + tail_noise
    assert clip_memory_with_pinned_blocks(plain_long, limit, original_chars=len(plain_long), retrieval_hint=hint) == clip_injection_middle(
        plain_long, limit, original_chars=len(plain_long), retrieval_hint=hint
    )


def test_storage_memory_injection_uses_pinned_clipping_for_small_window() -> None:
    r = redis.Redis(db=7)
    uid = "synth_pin_window_user"
    aid = "synth_pin_agent"
    try:
        set_agentf_text(r, uid, f"{aid}/SOUL.md", "你是合成测试助手。")
        long_mem = (
            ("头部项目记录：" + "记录条目。" * 600)
            + "\n- 协作偏好（长期）：关键偏好锚点ALPHA_KEEP_ME。\n"
            + ("尾部项目记录：" + "补充条目。" * 600)
        )
        set_agentf_text(r, uid, f"{aid}/MEMORY.md", long_mem)
        # 128K window -> memory_long cap = 4096 chars (well below len(long_mem))
        sec = get_agent_memory_system_section_text(r, uid, aid, window_tokens=128_000)
        assert "关键偏好锚点ALPHA_KEEP_ME" in sec
        assert "memory_recall" in sec
    finally:
        r.delete(f"agent:{uid}:{aid}", f"user_agents:{uid}")


# ── 4. Atomic CAS & field-level concurrency safety on plain & encrypted agents ─


def test_concurrent_different_fields_merge_without_data_loss_and_preserve_ciphertexts() -> None:
    r = redis.Redis(db=7)
    uid = "synth_cas_enc_user"
    aid = "synth_cas_agent"
    k_agent = os.urandom(32)
    key = f"agent:{uid}:{aid}"
    tok = set_active_kagent(k_agent)
    try:
        base_rec: Dict[str, Any] = {
            "version": 1,
            "agent_id": aid,
            "encrypted": True,
            "k_agent_blob": "synthetic-blob-b64",
            "soul": "合成人设原文",
            "memory": "初始长期记忆",
            "memory_recent": "初始近期记忆",
            "memory_days": {"2026-12-30": "今日按日记录"},
        }
        r.set(key, json.dumps(encrypt_agent_record_for_storage(base_rec, k_agent), ensure_ascii=False))
        r.sadd(f"user_agents:{uid}", aid)

        before_raw = json.loads(r.get(key).decode("utf-8"))
        orig_soul_ct = before_raw["soul_ciphertext"]
        orig_days_ct = before_raw["memory_days_ciphertext"]

        # Simulate a concurrent writer updating MEMORY.md right before our pipeline EXECs MEMORY_RECENT.md
        orig_pipeline = r.pipeline
        injected_race = {"done": False}

        class _RacingPipeline:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            def watch(self, *names: Any) -> Any:
                return self._inner.watch(*names)

            def multi(self) -> Any:
                if not injected_race["done"]:
                    injected_race["done"] = True
                    # Concurrent writer modifies a DIFFERENT field (memory) via normal Redis connection
                    other_r = redis.Redis(db=7)
                    set_agentf_text(other_r, uid, f"{aid}/MEMORY.md", "并发写入者更新后的长期记忆")
                return self._inner.multi()

            def execute(self, raise_on_error: bool = True) -> Any:
                return self._inner.execute(raise_on_error=raise_on_error)

            def reset(self) -> Any:
                return self._inner.reset()

        r_race = redis.Redis(db=7)
        r_race.pipeline = lambda transaction=True: _RacingPipeline(orig_pipeline(transaction=transaction))  # type: ignore[method-assign]

        # Our writer updates MEMORY_RECENT.md with expected_text -> triggers WatchError once, retries & merges!
        set_agentf_text(
            r_race,
            uid,
            f"{aid}/MEMORY_RECENT.md",
            "更新后的近期记忆",
            expected_text="初始近期记忆",
        )
        assert injected_race["done"] is True

        # Both fields survived; untouched ciphertexts are byte-for-byte identical!
        assert get_agentf_text(r, uid, f"{aid}/MEMORY.md") == "并发写入者更新后的长期记忆"
        assert get_agentf_text(r, uid, f"{aid}/MEMORY_RECENT.md") == "更新后的近期记忆"
        assert get_agentf_text(r, uid, f"{aid}/SOUL.md") == "合成人设原文"
        assert get_agentf_text(r, uid, f"{aid}/memory/2026-12-30.md") == "今日按日记录"

        after_raw = json.loads(r.get(key).decode("utf-8"))
        assert after_raw["soul_ciphertext"] == orig_soul_ct
        assert after_raw["memory_days_ciphertext"] == orig_days_ct
        assert after_raw["k_agent_blob"] == "synthetic-blob-b64"
    finally:
        clear_active_kagent(tok)
        r.delete(key, f"user_agents:{uid}")


def test_same_field_concurrent_conflict_raises_and_preserves_newer_write() -> None:
    r = redis.Redis(db=7)
    uid = "synth_cas_conflict_user"
    aid = "synth_conflict_agent"
    try:
        set_agentf_text(r, uid, f"{aid}/SOUL.md", "旧人设")
        set_agentf_text(r, uid, f"{aid}/MEMORY.md", "版本A")

        snap_text, snap_ts, snap_sha = get_agentf_snapshot(r, uid, f"{aid}/MEMORY.md")
        assert snap_text == "版本A"

        # Another writer updates the SAME field to 版本B
        set_agentf_text(r, uid, f"{aid}/MEMORY.md", "版本B", expected_text="版本A")

        # Stale writer using expected_text, expected_field_sha256, or expected_updated_at must fail
        with pytest.raises(AgentRecordConflictError):
            set_agentf_text(r, uid, f"{aid}/MEMORY.md", "陈旧覆盖1", expected_text=snap_text)
        with pytest.raises(AgentRecordConflictError):
            set_agentf_text(r, uid, f"{aid}/MEMORY.md", "陈旧覆盖2", expected_field_sha256=snap_sha)
        with pytest.raises(AgentRecordConflictError):
            set_agentf_text(r, uid, f"{aid}/MEMORY.md", "陈旧覆盖3", expected_updated_at=snap_ts)

        # Newer write remains untouched
        assert get_agentf_text(r, uid, f"{aid}/MEMORY.md") == "版本B"
    finally:
        r.delete(f"agent:{uid}:{aid}", f"user_agents:{uid}")


def test_encrypted_clear_without_kagent_fails_loud_and_legacy_plain_compat() -> None:
    r = redis.Redis(db=7)
    uid = "synth_compat_user"
    aid_enc = "enc_agent"
    aid_old = "legacy_plain_agent"
    k_agent = os.urandom(32)
    try:
        # 1. Encrypted agent: clearing field without active K_agent MUST fail loud
        tok = set_active_kagent(k_agent)
        try:
            enc_rec = encrypt_agent_record_for_storage(
                {"version": 1, "agent_id": aid_enc, "encrypted": True, "soul": "密文人设", "memory": "密文记忆"},
                k_agent,
            )
            r.set(f"agent:{uid}:{aid_enc}", json.dumps(enc_rec, ensure_ascii=False))
            r.sadd(f"user_agents:{uid}", aid_enc)
        finally:
            clear_active_kagent(tok)

        with pytest.raises(RuntimeError):
            set_agentf_text(r, uid, f"{aid_enc}/MEMORY.md", "")

        # 2. Legacy plaintext record (no memory_days, no encrypted flag) works seamlessly
        r.set(f"agent:{uid}:{aid_old}", json.dumps({"soul": "老明文人设"}, ensure_ascii=False))
        r.sadd(f"user_agents:{uid}", aid_old)
        set_agentf_text(r, uid, f"{aid_old}/MEMORY.md", "老记录新记忆")
        prof = set_agent_profile(r, uid, aid_old, display_name="测试名", call_name="小测")
        assert prof["display_name"] == "测试名" and prof["call_name"] == "小测"
        assert get_agentf_text(r, uid, f"{aid_old}/SOUL.md") == "老明文人设"
        assert get_agentf_text(r, uid, f"{aid_old}/MEMORY.md") == "老记录新记忆"
        assert get_agent_profile(r, uid, aid_old)["display_name"] == "测试名"
    finally:
        r.delete(f"agent:{uid}:{aid_enc}", f"agent:{uid}:{aid_old}", f"user_agents:{uid}")


def test_cas_refuses_silent_downgrade_when_redis_lacks_pipeline() -> None:
    """Audit 1: CAS writes MUST fail loud rather than silently downgrading on a pipeline-less proxy."""

    class _NoPipelineRedis:
        def __init__(self) -> None:
            self._kv: Dict[str, bytes] = {}
            self._sets: Dict[str, set[str]] = {}

        def get(self, name: Any) -> Any:
            return self._kv.get(str(name))

        def set(self, name: Any, value: Any, **kwargs: Any) -> bool:
            self._kv[str(name)] = value.encode("utf-8") if isinstance(value, str) else bytes(value)
            return True

        def exists(self, name: Any) -> int:
            return 1 if str(name) in self._kv else 0

        def sadd(self, name: str, *values: Any) -> int:
            s = self._sets.setdefault(name, set())
            before = len(s)
            for v in values:
                s.add(str(v))
            return len(s) - before

        def delete(self, *names: Any) -> int:
            cnt = 0
            for n in names:
                if self._kv.pop(str(n), None) is not None:
                    cnt += 1
            return cnt

    fake = _NoPipelineRedis()
    # Non-CAS seed write works for minimal test doubles
    set_agentf_text(fake, "u_nopipe", "a1/SOUL.md", "测试人设")  # type: ignore[arg-type]
    set_agentf_text(fake, "u_nopipe", "a1/MEMORY.md", "原文")  # type: ignore[arg-type]
    # Any CAS precondition MUST fail loud instead of silently writing non-atomically
    with pytest.raises(RuntimeError, match="pipeline"):
        set_agentf_text(fake, "u_nopipe", "a1/MEMORY.md", "新文", expected_text="原文")  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="pipeline"):
        set_agentf_text(fake, "u_nopipe", "a1/MEMORY.md", "新文", expected_updated_at="2026-01-01T00:00:00Z")  # type: ignore[arg-type]
    assert get_agentf_text(fake, "u_nopipe", "a1/MEMORY.md") == "原文"  # type: ignore[arg-type]


def test_get_agentf_snapshot_reads_redis_exactly_once_for_consistency() -> None:
    """Audit 2: get_agentf_snapshot reads agent:{uid}:{aid} in a SINGLE GET so text & updated_at match."""
    r = redis.Redis(db=7)
    uid = "synth_snap_once_user"
    aid = "snap_agent"
    k_agent = os.urandom(32)
    key = f"agent:{uid}:{aid}"
    tok = set_active_kagent(k_agent)
    try:
        enc_rec = encrypt_agent_record_for_storage(
            {"version": 1, "agent_id": aid, "encrypted": True, "soul": "人设", "memory": "一致正文", "updated_at": "2026-12-30T01:00:00Z"},
            k_agent,
        )
        r.set(key, json.dumps(enc_rec, ensure_ascii=False))
        r.sadd(f"user_agents:{uid}", aid)

        get_calls: List[str] = []

        class _CountingGetProxy:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def get(self, name: Any) -> Any:
                get_calls.append(str(name))
                return self._inner.get(name)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        proxy = _CountingGetProxy(r)
        text, updated_at, sha = get_agentf_snapshot(proxy, uid, f"{aid}/MEMORY.md")  # type: ignore[arg-type]
        assert text == "一致正文"
        assert updated_at == "2026-12-30T01:00:00Z"
        assert len(sha) == 64
        assert get_calls == [key], f"expected single GET on {key}, got {get_calls}"
    finally:
        clear_active_kagent(tok)
        r.delete(key, f"user_agents:{uid}")


def test_dream_restore_uses_atomic_cas_and_preserves_other_fields() -> None:
    """Audit 3: restore_dream_snapshot enforces expected_updated_at by default, refuses pipeline-less proxy, and keeps soul/profile."""
    from agent.memory_system.dream import restore_dream_snapshot, snapshot_agent_memory

    r = redis.Redis(db=7)
    uid = "synth_dream_cas_user"
    aid = "dream_agent"
    k_agent = os.urandom(32)
    key = f"agent:{uid}:{aid}"
    snap_key = ""
    tok = set_active_kagent(k_agent)
    try:
        enc_rec = encrypt_agent_record_for_storage(
            {"version": 1, "agent_id": aid, "encrypted": True, "k_agent_blob": "blob1", "soul": "原人设", "memory": "旧记忆"},
            k_agent,
        )
        r.set(key, json.dumps(enc_rec, ensure_ascii=False))
        r.sadd(f"user_agents:{uid}", aid)
        snap_key = snapshot_agent_memory(r, uid, aid, "20261230T010000Z") or ""
        assert snap_key

        set_agentf_text(r, uid, f"{aid}/MEMORY.md", "新记忆", expected_text="旧记忆")
        set_agent_profile(r, uid, aid, display_name="新显示名")
        _, current_ts, _ = get_agentf_snapshot(r, uid, f"{aid}/MEMORY.md")

        # 1. Missing expected_updated_at with default force=False MUST be refused (no unconditional overwrite)
        no_ver = restore_dream_snapshot(r, uid, aid, "20261230T010000Z")
        assert no_ver["ok"] is False and "expected_updated_at" in no_ver["note"]
        assert get_agentf_text(r, uid, f"{aid}/MEMORY.md") == "新记忆"

        # 2. Stale expected_updated_at refuses rollback
        bad = restore_dream_snapshot(r, uid, aid, "20261230T010000Z", expected_updated_at="stale-ts")
        assert bad["ok"] is False and "冲突" in bad["note"]
        assert get_agentf_text(r, uid, f"{aid}/MEMORY.md") == "新记忆"

        # 3. Pipeline-less Redis proxy is refused even with force=True (require_atomic=True always)
        class _NoPipeProxy:
            def get(self, k: str) -> Any:
                return r.get(k)

            def set(self, k: str, v: Any) -> Any:
                return r.set(k, v)

        no_pipe_res = restore_dream_snapshot(_NoPipeProxy(), uid, aid, "20261230T010000Z", force=True)
        assert no_pipe_res["ok"] is False and "pipeline" in no_pipe_res["note"]
        assert get_agentf_text(r, uid, f"{aid}/MEMORY.md") == "新记忆"

        # 4. Matching expected_updated_at restores memory ciphertext without clobbering display_name or soul
        ok = restore_dream_snapshot(r, uid, aid, "20261230T010000Z", expected_updated_at=current_ts)
        assert ok["ok"] is True
        assert get_agentf_text(r, uid, f"{aid}/MEMORY.md") == "旧记忆"
        assert get_agent_profile(r, uid, aid)["display_name"] == "新显示名"
        assert get_agentf_text(r, uid, f"{aid}/SOUL.md") == "原人设"

        # 5. Explicit force=True performs unconditional atomic rollback on real Redis
        set_agentf_text(r, uid, f"{aid}/MEMORY.md", "再次更新记忆", expected_text="旧记忆")
        forced = restore_dream_snapshot(r, uid, aid, "20261230T010000Z", force=True)
        assert forced["ok"] is True
        assert get_agentf_text(r, uid, f"{aid}/MEMORY.md") == "旧记忆"
        assert get_agent_profile(r, uid, aid)["display_name"] == "新显示名"
    finally:
        clear_active_kagent(tok)
        r.delete(key, f"user_agents:{uid}")
        if snap_key:
            r.delete(snap_key)


def test_legacy_soul_snapshot_read_and_cas_write_consistency() -> None:
    """Audit 2b: legacy agentf:{uid}/{aid}/SOUL.md fallback matches get_agentf_snapshot + set_agentf_text CAS."""
    r = redis.Redis(db=7)
    uid = "synth_legacy_soul_user"
    aid = "legacy_agent"
    rec_key = f"agent:{uid}:{aid}"
    legacy_key = f"agentf:{uid}/{aid}/SOUL.md"
    try:
        r.delete(rec_key, legacy_key, f"user_agents:{uid}")
        r.set(legacy_key, "旧键人设正文")

        text, updated_at, sha = get_agentf_snapshot(r, uid, f"{aid}/SOUL.md")
        assert text == "旧键人设正文"
        assert updated_at == ""
        assert len(sha) == 64

        # Wrong expected_text must be rejected against legacy soul fallback
        with pytest.raises(AgentRecordConflictError):
            set_agentf_text(r, uid, f"{aid}/SOUL.md", "新人设", expected_text="不匹配旧文")
        assert r.get(rec_key) is None

        # Matching expected_text migrates cleanly into agent:{uid}:{aid}
        set_agentf_text(r, uid, f"{aid}/SOUL.md", "迁移后新人设", expected_text="旧键人设正文")
        assert get_agentf_text(r, uid, f"{aid}/SOUL.md") == "迁移后新人设"
    finally:
        r.delete(rec_key, legacy_key, f"user_agents:{uid}")


def test_pinned_clipping_overflow_tiny_windows_tail_straddle_and_order() -> None:
    """Audit 4: verify bounded overflow truncation, tiny window fallback, tail straddling, order & <=max_chars."""
    hint = memory_injection_retrieval_hint("synth_agent", "MEMORY.md")

    # 1. Budget overflow (>30% pin_cap) + order preservation across multiple pinned blocks
    head = "头部占位" * 400 + "\n"
    p1 = "- 协作偏好（长期）：第一块规则_ORDER_1，" + ("细节条款。" * 80) + "\n"
    mid = "中段杂项" * 200 + "\n"
    p2 = "- **委派（直至改口）**：第二块规则_ORDER_2，" + ("补充条款。" * 160) + "\n"
    tail = "尾部占位" * 400
    doc = head + p1 + mid + p2 + tail

    for lim in (60, 120, 260, 400, 800, 2000, 4000):
        out = clip_memory_with_pinned_blocks(doc, lim, original_chars=len(doc), retrieval_hint=hint)
        assert len(out) <= lim, f"exceeded limit={lim}: got {len(out)}"

    # At limit=4000, pin_cap=1200 < len(p1)+len(p2), so p1 fits before p2 and overflow is bounded with ellipsis
    out4k = clip_memory_with_pinned_blocks(doc, 4000, original_chars=len(doc), retrieval_hint=hint)
    assert "第一块规则_ORDER_1" in out4k
    assert "第二块规则_ORDER_2" in out4k
    assert out4k.index("第一块规则_ORDER_1") < out4k.index("第二块规则_ORDER_2")
    assert "…" in out4k

    # At tiny limit=260, pin_cap=78 <= header+32 -> falls back cleanly to clip_injection_middle
    assert clip_memory_with_pinned_blocks(doc, 260, original_chars=len(doc), retrieval_hint=hint) == clip_injection_middle(
        doc, 260, original_chars=len(doc), retrieval_hint=hint
    )

    # 2. Straddling tail cut boundary preserves both left and right halves of the pinned section
    tail_straddle_doc = (
        ("头部记录" * 500)
        + "\n## 可复用的协作经验\n- 经验前段_TAIL_LEFT_OK\n"
        + ("常规协作条目。" * 30)
        + "\n- 经验后段_TAIL_RIGHT_OK\n"
        + ("尾部事实" * 280)
    )
    out_ts = clip_memory_with_pinned_blocks(tail_straddle_doc, 3200, original_chars=len(tail_straddle_doc), retrieval_hint=hint)
    assert len(out_ts) <= 3200
    assert "经验前段_TAIL_LEFT_OK" in out_ts
    assert "经验后段_TAIL_RIGHT_OK" in out_ts

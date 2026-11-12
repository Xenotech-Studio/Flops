"""agent.conversation_system.compress（产品适配层）与 flops_agent.engine.compaction
（框架机制）的行为一致性 + compress.py 剩余公开函数的回归测试。

compress.py 原来零测试覆盖。这批测试分两代：
1. 下沉重构期间写的"新函数必须与旧函数在相同输入下产出相同结果"对照测试，验证framework
   port 忠实；重构完成后 compress.py 删掉了被下沉吸收的私有函数自己的拷贝，只保留：
   一层瘦适配（配置读取 + 模型窗口解析 + LLM 路由 + Redis 编排）+ 仍对外暴露的公开函数。
   底层原语（tiering/soft-trim/图片策略等）不再有"old 版本"可比——它们只剩框架这一份，
   被下方 expand_canonical_to_llm_messages / build_llm_messages_with_context_projection
   等端到端测试间接覆盖。
2. compress.py 现在剩下的公开函数（estimate_tokens / repair_stale_context_summary /
   build_llm_messages_with_context_projection / ...）与框架函数对照，作为这块产品适配层
   自己的回归测试——它已经不是纯框架代码，但仍然是这整块机制唯一的测试覆盖来源。

对比方式：把 ``compress._flops_config`` 打成 ``None``（模拟"config.py 未覆写任何
FLOPS_CONTEXT_*/FLOPS_TOK_*/... 键"），这样 compress.py 的 ``_cfg_*`` 读取全部落到它们
自己代码里写的硬编码默认值——直接对应框架 dataclass 字段的默认值，与线上 config.py 实际
配的什么数字无关（那是"我搬的逻辑对不对"的问题，不是"线上配置是什么"的问题）。
"""
from __future__ import annotations

import asyncio
import sys
from typing import Any, Dict, List

import pytest

from agent.conversation_system import compress as old
from flops_agent.engine import compaction as new
from flops_agent.seams.compaction_store import CompactionRecord


class _FakeConfigCompressEnabled:
    """``context_compress_enabled()`` 默认 False（线上需显式开）；规划/repair 这组测试要让
    旧函数真的走到判定逻辑，所以单独给它一个只设了这一个键的假 config，其余键仍落到
    旧函数自己的硬编码默认值（不污染"我搬的默认数字对不对"这件事）。"""

    FLOPS_CONTEXT_COMPRESS_ENABLED = True


@pytest.fixture(autouse=True)
def _no_config_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(old, "_flops_config", None)
    old._MODEL_MAX_INPUT_CACHE.clear()


@pytest.fixture
def _compress_enabled_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(old, "_flops_config", _FakeConfigCompressEnabled())
    old._MODEL_MAX_INPUT_CACHE.clear()


def _fmt(meta: Dict[str, Any]) -> str:
    parts: List[str] = []
    if meta.get("timestamp"):
        parts.append(f"sent_at={meta['timestamp']}")
    if meta.get("device_id"):
        parts.append(f"device_id={meta['device_id']}")
    for k, v in meta.items():
        if k in ("timestamp", "device_id", "isMeta", "flops_attachments") or v is None:
            continue
        parts.append(f"{k}={v}")
    return "; ".join(parts) if parts else ""


def _default_config() -> new.ProjectionConfig:
    return new.ProjectionConfig(tool_soft_trim_exempt_names=frozenset({"doc_read", "doc_paper_read"}))


def _default_policy() -> new.CompactionPolicy:
    return new.CompactionPolicy(enabled=True)


# ---------------------------------------------------------------------------
# token 估算
# ---------------------------------------------------------------------------

ESTIMATE_SAMPLES = [
    "",
    "hello world, this is a plain latin sentence with some punctuation!",
    "你好世界，这是一段中文测试文本，包含标点符号和数字123。",
    "mixed 中英 content 混排 with numbers 12345 and punctuation，测试一下。",
    "a" * 5000,
    "中" * 5000,
]


@pytest.mark.parametrize("text", ESTIMATE_SAMPLES)
def test_estimate_tokens_parity(text: str) -> None:
    assert old.estimate_tokens(text) == _default_config().estimate_tokens(text)


def test_assistant_projection_weight_includes_reasoning_once() -> None:
    cfg = _default_config()
    base = {"role": "assistant", "content": "正文", "tool_calls": []}
    with_reasoning = {
        **base,
        "reasoning_content": "这段思考会被恢复到最终模型 wire，因此必须占投影预算。",
        # 历史别名同时存在时只应择一，避免重复预算。
        "thinking": "不得重复计算",
    }
    expected = cfg.estimate_tokens("这段思考会被恢复到最终模型 wire，因此必须占投影预算。")
    assert (
        cfg.assistant_projection_char_weight(with_reasoning, unit="token")
        - cfg.assistant_projection_char_weight(base, unit="token")
        == expected
    )


def test_emergency_wire_trim_overrides_exempt_tool_without_breaking_protocol() -> None:
    """硬闸失败时 doc_read 也必须让位于供应商窗口；历史原文不在这里改写。"""
    original = "文档正文" * 10_000
    messages = [
        {
            "role": "assistant",
            "content": "准备编辑",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "doc_read", "arguments": "{}"}}],
            "reasoning_content": "思考" * 10_000,
        },
        {"role": "tool", "tool_call_id": "call_1", "content": original},
    ]
    wire, trimmed = old.emergency_trim_wire_messages(messages, max_chars_per_field=800)
    assert trimmed == 2
    assert wire[0]["tool_calls"] == messages[0]["tool_calls"]
    assert wire[1]["tool_call_id"] == "call_1"
    assert len(wire[0]["reasoning_content"]) <= 800
    assert len(wire[1]["content"]) <= 800
    assert messages[1]["content"] == original, "emergency trim must never mutate canonical history"


def test_hard_drain_reports_failure_instead_of_fail_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """无可继续的 summary plan 时，调用方必须得到 False，而不是继续照发。"""
    monkeypatch.setattr(old, "context_compress_enabled", lambda: True)
    monkeypatch.setattr(old, "verbatim_hard_max_tokens", lambda _model: 100)
    monkeypatch.setattr(old, "combined_projection_decision_tokens", lambda *_a, **_k: 101)
    monkeypatch.setattr(old, "borrow_inflight_compaction_task", lambda *_a: None)
    monkeypatch.setattr(old, "_run_compaction_worker_sync", lambda **_k: {"status": "no_plan"})
    monkeypatch.setattr(old, "refresh_compaction_state_from_redis", lambda *_a: False)
    monkeypatch.setattr(old, "repair_stale_context_summary", lambda *_a, **_k: False)
    monkeypatch.setattr(old, "_plan_new_compaction", lambda *_a, **_k: None)
    assert asyncio.run(
        old.await_context_compaction_if_past_hard_limit(
            user_id="u", conversation_id="c", redis_client=object(), redis_key="k",
            meta={"messages": []}, main_model_id="test", max_drain_rounds=1,
        )
    ) is False


def test_combined_projection_prefers_cjk_aware_fixed_overhead_tokens() -> None:
    conv: Dict[str, Any] = {"messages": [], "context_summaries": [], "active_context_summary_id": None}
    assert old.combined_projection_decision_tokens(
        conv,
        primary_system_l1_chars=10_000,
        tools_schema_l1_chars=10_000,
        primary_system_l1_tokens=321,
        tools_schema_l1_tokens=654,
    ) == 975


def test_framework_policy_prefers_known_fixed_overhead_tokens() -> None:
    cfg = _default_config()
    policy = _default_policy()
    assert policy.decision_overhead_tokens(
        cfg,
        primary_system_l1_chars=10_000,
        tools_schema_l1_chars=10_000,
        primary_system_l1_tokens=321,
        tools_schema_l1_tokens=654,
    ) == 975


# 底层原语（compute_tool_tiers / soft_trim_tool_text / trim_user_content / trim_tool_calls_args /
# apply_image_recency_policy / content_text_and_image_count）不再各自留一份"old vs new"对照——
# 它们已经从 compress.py 里删除（compress.py 不再有自己的拷贝，只剩框架这一份），继续对照会比
# 一份不存在。这些原语仍然被端到端覆盖：expand_canonical_to_llm_messages /
# build_llm_messages_with_context_projection 的对照测试（下方）内部逐一调用了它们。




# ---------------------------------------------------------------------------
# 读时投影：canonical → wire（整段对比）
# ---------------------------------------------------------------------------

def _synthetic_conversation(n: int) -> List[Dict[str, Any]]:
    msgs: List[Dict[str, Any]] = []
    for i in range(n):
        msgs.append({
            "role": "user", "content": f"用户第 {i} 轮问题，带一些中文内容和 English mixed text。" * 3,
            "metadata": {"timestamp": 1000 + i, "device_id": "dev1"},
        })
        msgs.append({
            "role": "assistant", "content": f"助手第 {i} 轮回答，解释了一些细节。",
            "tool_calls": [{"id": f"tc{i}", "type": "function", "function": {"name": "search", "arguments": f'{{"q":"query {i}"}}' }}],
        })
        msgs.append({"role": "tool", "tool_call_id": f"tc{i}", "content": f"搜索结果 {i}：" + ("内容 " * 200)})
    return msgs


@pytest.mark.parametrize("n", [1, 5, 20, 60])
def test_expand_canonical_to_llm_messages_parity(n: int) -> None:
    msgs = _synthetic_conversation(n)
    cfg = _default_config()
    old_out = old.expand_canonical_to_llm_messages(msgs, format_metadata=_fmt)
    new_out = cfg.expand_canonical_to_llm_messages(msgs, format_metadata=_fmt)
    assert old_out == new_out


def test_expand_canonical_grade_false_is_verbatim_and_matches() -> None:
    msgs = _synthetic_conversation(10)
    cfg = _default_config()
    old_out = old.expand_canonical_to_llm_messages(msgs, format_metadata=_fmt, grade=False)
    new_out = cfg.expand_canonical_to_llm_messages(msgs, format_metadata=_fmt, grade=False)
    assert old_out == new_out


# ---------------------------------------------------------------------------
# 质量门
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "summary,transcript,prev",
    [
        ("", "some transcript", ""),
        ("short", "x" * 2000, ""),
        ("这是一段足够长的中文摘要内容。" * 100, "这是原始的中文对话记录。" * 200, ""),
        ("This is an English summary even though transcript was Chinese." * 50, "中文对话记录内容。" * 300, ""),
        ("重复行测试\n重复行测试\n重复行测试\n其它内容", "原文" * 500, ""),
    ],
)
def test_quality_gate_check_parity(summary: str, transcript: str, prev: str) -> None:
    assert old._quality_gate_check(summary, transcript, prev_text=prev) == new.quality_gate_check(
        summary, transcript, prev_text=prev
    )


# ---------------------------------------------------------------------------
# 压缩触发 / 切分规划 / repair（用 conversation dict 适配层跑旧函数，和框架纯函数对比结论）
# ---------------------------------------------------------------------------

def _dense_synthetic_conversation(n: int) -> List[Dict[str, Any]]:
    """比 ``_synthetic_conversation`` 更重的工具结果，用来在默认绝对阈值（64K token）下
    真正越过压缩触发线，而不是"两边都判定不需要压缩"的空洞通过。"""
    msgs: List[Dict[str, Any]] = []
    for i in range(n):
        msgs.append({
            "role": "user", "content": f"用户第 {i} 轮问题，带一些中文内容和 English mixed text。" * 3,
            "metadata": {"timestamp": 1000 + i, "device_id": "dev1"},
        })
        msgs.append({
            "role": "assistant", "content": f"助手第 {i} 轮回答，解释了一些细节。",
            "tool_calls": [{"id": f"tc{i}", "type": "function", "function": {"name": "search", "arguments": f'{{"q":"query {i}"}}'}}],
        })
        msgs.append({"role": "tool", "tool_call_id": f"tc{i}", "content": f"搜索结果 {i}：" + ("内容详情文字 " * 400)})
    return msgs


def test_plan_new_compaction_parity_long_conversation_actually_triggers(_compress_enabled_config: None) -> None:
    msgs = _dense_synthetic_conversation(200)
    conv: Dict[str, Any] = {"messages": msgs, "context_summaries": [], "active_context_summary_id": None}
    old_plan = old._plan_new_compaction(conv, 2000, 500, model_id=None)
    assert old_plan is not None, "fixture should actually cross the trigger threshold, not be a vacuous no-op comparison"

    cfg = _default_config()
    policy = new.CompactionPolicy(enabled=True)
    new_plan = new.plan_new_compaction(policy, cfg, msgs, None, _fmt, primary_system_l1_chars=2000, tools_schema_l1_chars=500, window_usable=0)

    assert new_plan is not None
    assert old_plan["prev_end"] == new_plan.prev_end
    assert old_plan["new_until"] == new_plan.new_until


def test_plan_new_compaction_parity_short_conversation_no_trigger(_compress_enabled_config: None) -> None:
    msgs = _synthetic_conversation(3)
    conv: Dict[str, Any] = {"messages": msgs, "context_summaries": [], "active_context_summary_id": None}
    old_plan = old._plan_new_compaction(conv, 0, 0, model_id=None)
    cfg = _default_config()
    policy = new.CompactionPolicy(enabled=True)
    new_plan = new.plan_new_compaction(policy, cfg, msgs, None, _fmt, window_usable=0)
    assert old_plan is None and new_plan is None


def test_repair_active_parity_stale_active_rehomes_or_clears(_compress_enabled_config: None) -> None:
    msgs = _dense_synthetic_conversation(200)
    archive = [
        {"id": "cs-1", "covers_exclusive_end": 30, "summary_text": "早期摘要内容 " * 200, "supersedes": None, "created_at": "t1"},
    ]
    conv: Dict[str, Any] = {
        "messages": msgs,
        "context_summaries": [dict(a) for a in archive],
        "active_context_summary_id": "cs-missing",
    }
    old_dirty = old.repair_stale_context_summary(conv, 2000, 500, model_id=None)
    assert old_dirty, "fixture should actually force a repair decision, not a vacuous no-op comparison"

    cfg = _default_config()
    policy = new.CompactionPolicy(enabled=True)
    records = [CompactionRecord(id=a["id"], covers_exclusive_end=a["covers_exclusive_end"], summary_text=a["summary_text"]) for a in archive]
    outcome = new.repair_active(
        policy, cfg, msgs, None, records, _fmt,
        active_id="cs-missing", primary_system_l1_chars=2000, tools_schema_l1_chars=500, window_usable=0,
    )

    assert old_dirty == outcome.changed
    assert conv.get("active_context_summary_id") == outcome.new_active_id


def test_repair_active_parity_never_had_active_is_noop(_compress_enabled_config: None) -> None:
    """与上一条对照：active_context_summary_id 从没设过（不是悬空指针）时，找不到可 rehome
    的候选应该什么都不做——这是能区分"从没设过"和"指向的记录已消失"两种情况的关键分支。"""
    msgs = _dense_synthetic_conversation(200)
    conv: Dict[str, Any] = {"messages": msgs, "context_summaries": [], "active_context_summary_id": None}
    old_dirty = old.repair_stale_context_summary(conv, 2000, 500, model_id=None)
    assert old_dirty is False

    cfg = _default_config()
    policy = new.CompactionPolicy(enabled=True)
    outcome = new.repair_active(
        policy, cfg, msgs, None, [], _fmt,
        active_id=None, primary_system_l1_chars=2000, tools_schema_l1_chars=500, window_usable=0,
    )
    assert outcome.changed is False


# ---------------------------------------------------------------------------
# 摘要 transcript 序列化 + 带 active 摘要的完整 wire 构造
# ---------------------------------------------------------------------------

def test_serialize_messages_for_summary_parity() -> None:
    msgs = _synthetic_conversation(15)
    cfg = _default_config()
    assert old.serialize_messages_for_summary(msgs, 0, len(msgs)) == new.serialize_messages_for_summary(cfg, msgs, 0, len(msgs))
    assert old.serialize_messages_for_summary(msgs, 5, 20) == new.serialize_messages_for_summary(cfg, msgs, 5, 20)


def test_build_from_scratch_transcript_parity_no_truncation() -> None:
    msgs = _synthetic_conversation(10)
    cfg = _default_config()
    old_t = old._build_from_scratch_transcript(msgs, len(msgs))
    new_t = new.build_from_scratch_transcript(cfg, msgs, len(msgs), _fmt, max_transcript_chars=80_000)
    assert old_t == new_t


def test_build_from_scratch_transcript_parity_with_truncation() -> None:
    msgs = _dense_synthetic_conversation(80)
    cfg = _default_config()
    old_t = old._build_from_scratch_transcript(msgs, len(msgs))
    new_t = new.build_from_scratch_transcript(cfg, msgs, len(msgs), _fmt, max_transcript_chars=old.max_transcript_chars_for_summary())
    assert old_t == new_t
    # 确认这条测试真的走了截断分支，不是空洞通过
    assert "Earlier" in old_t and "truncated due to transcript cap" in old_t


def test_build_llm_messages_with_context_projection_parity_with_active_summary(_compress_enabled_config: None) -> None:
    """全流程对照：真实调用点在"构造 wire"之前总是先 repair 一遍 active（build 本身是纯函数，
    不做 repair——见其文档字符串），所以这条测试也先跑 repair 再 build，两侧用同一个决策。"""
    msgs = _synthetic_conversation(60)
    active_record = {
        "id": "cs-1",
        "covers_exclusive_end": 40,
        "summary_text": "这是此前对话的压缩摘要，包含关键决策与进度。" * 30,
        "supersedes": None,
        "created_at": "t1",
    }
    conv: Dict[str, Any] = {
        "messages": msgs,
        "context_summaries": [dict(active_record)],
        "active_context_summary_id": "cs-1",
    }
    old.repair_stale_context_summary(conv, 0, 0, model_id=None)
    old_out = old.build_llm_messages_with_context_projection(msgs, conv, format_metadata=_fmt)

    cfg = _default_config()
    policy = new.CompactionPolicy(enabled=True)
    record = CompactionRecord(
        id=active_record["id"],
        covers_exclusive_end=active_record["covers_exclusive_end"],
        summary_text=active_record["summary_text"],
    )
    outcome = new.repair_active(policy, cfg, msgs, record, [record], _fmt, active_id="cs-1")
    active_after_repair = record if (not outcome.changed or outcome.new_active_id == record.id) else None
    # 覆盖范围有效就保留摘要；尾部大小只影响规划和本次窗口。
    assert outcome.changed is False
    assert active_after_repair is record
    assert conv.get("active_context_summary_id") == "cs-1"

    new_out = new.build_context_projection(
        cfg, msgs, active_after_repair, format_metadata=_fmt,
        min_tail_tokens=old.verbatim_min_tail_tokens(),
        min_tail_messages=old.verbatim_min_tail_messages(),
        max_total_tokens=old.context_wire_safe_tokens(None),
        reinject_tool_results_count=old.reinject_tool_results_count(),
        reinject_budget_chars=old.reinject_budget_chars(),
    ).messages
    assert old_out == new_out


def test_build_llm_messages_with_context_projection_parity_active_summary_survives_repair(_compress_enabled_config: None) -> None:
    """覆盖直接沿用有效摘要的正常请求。"""
    msgs = _synthetic_conversation(250)
    active_record = {
        "id": "cs-1",
        "covers_exclusive_end": 60,
        "summary_text": "这是此前对话的压缩摘要，包含关键决策与进度。" * 5,
        "supersedes": None,
        "created_at": "t1",
    }
    conv: Dict[str, Any] = {
        "messages": msgs,
        "context_summaries": [dict(active_record)],
        "active_context_summary_id": "cs-1",
    }
    old.repair_stale_context_summary(conv, 0, 0, model_id=None)
    assert conv.get("active_context_summary_id") == "cs-1", "fixture should keep the active summary alive through repair"
    old_out = old.build_llm_messages_with_context_projection(msgs, conv, format_metadata=_fmt)

    cfg = _default_config()
    policy = new.CompactionPolicy(enabled=True)
    record = CompactionRecord(
        id=active_record["id"],
        covers_exclusive_end=active_record["covers_exclusive_end"],
        summary_text=active_record["summary_text"],
    )
    outcome = new.repair_active(policy, cfg, msgs, record, [record], _fmt, active_id="cs-1")
    assert outcome.changed is False

    new_out = new.build_llm_messages_with_context_projection(
        cfg, msgs, record, format_metadata=_fmt,
        reinject_tool_results_count=old.reinject_tool_results_count(),
        reinject_budget_chars=old.reinject_budget_chars(),
    )
    assert old_out == new_out


def test_build_llm_messages_with_context_projection_parity_no_active() -> None:
    msgs = _synthetic_conversation(10)
    conv: Dict[str, Any] = {"messages": msgs, "context_summaries": [], "active_context_summary_id": None}
    old_out = old.build_llm_messages_with_context_projection(msgs, conv, format_metadata=_fmt)
    cfg = _default_config()
    new_out = new.build_llm_messages_with_context_projection(cfg, msgs, None, format_metadata=_fmt)
    assert old_out == new_out

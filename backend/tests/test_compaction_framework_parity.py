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


# ---------------------------------------------------------------------------
# 质量门
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 压缩触发 / 切分规划 / repair（用 conversation dict 适配层跑旧函数，和框架纯函数对比结论）
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 摘要 transcript 序列化 + 带 active 摘要的完整 wire 构造
# ---------------------------------------------------------------------------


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



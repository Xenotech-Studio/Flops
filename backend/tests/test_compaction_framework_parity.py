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


def test_quality_gate_soft_heuristics_and_objective_blank_boundary() -> None:
    """修复候选基线：长度目标与 800/语种仅作软提示与软诊断，硬门仅拒空白摘要。"""
    prev_summary = "摘要" * 19_315
    assert len(prev_summary) == 38_630
    transcript = "这是一段合成中文对话历史记录，用于校验质量门硬/软边界。" * 40

    policy = new.DEFAULT_SUMMARY_LENGTH_POLICY
    assert 1 <= policy.soft_minimum_chars <= policy.target_min_chars <= policy.target_max_chars

    prompt = new.format_summary_prompt(transcript, prev_text=prev_summary, length_policy=policy)
    assert f"{policy.target_min_chars}–{policy.target_max_chars} characters" in prompt
    assert "guidance only, not a hard quota" in prompt
    assert "38630 characters" in prompt
    assert "without treating its character count as a hard length quota" in prompt

    # 38630 -> 15405：通过硬门且无软诊断告警
    candidate = "摘" * 15_405
    assert new.quality_gate_diagnostics(candidate, transcript, prev_text=prev_summary, enabled=True) is None
    assert old.check_context_summary(candidate, transcript, prev_summary) is None
    assert old._quality_gate_check(candidate, transcript, prev_text=prev_summary) is None
    assert old.context_summary_advisories(candidate, transcript, prev_summary) == []

    # 仅空白/全空格触发硬门拒绝
    for blank in ("", "   \n\t "):
        expected = {"code": "empty_summary", "summary_chars": 0, "minimum_chars": 1}
        assert new.quality_gate_diagnostics(blank, transcript, prev_text=prev_summary, enabled=True) == expected
        assert old.check_context_summary(blank, transcript, prev_summary) == expected
        assert old._quality_gate_check(blank, transcript, prev_text=prev_summary) == "empty_summary"

    translated = old.translate_compaction_outcome("skip:quality_gate")
    assert translated["ok"] is False
    assert translated["compacted"] is False
    assert translated["status"] == "failed"
    assert translated["http_status"] == 422
    assert translated["code"] == "quality_gate"


@pytest.mark.parametrize(
    ("candidate", "transcript", "prev_text", "expected_hard", "expected_advisories"),
    [
        ("", "中文合成历史" * 50, "", "empty_summary", []),
        ("   \n\t ", "中文合成历史" * 50, "摘要" * 19_315, "empty_summary", []),
        (
            "已完成目标A，保留规则B，下一步修复配置文件与回归测试。",
            "中文合成历史" * 50,
            "摘要" * 19_315,
            None,
            ["short_summary"],
        ),
        ("摘" * 799, "中文合成历史" * 50, "摘要" * 19_315, None, ["short_summary"]),
        ("摘" * 800, "中文合成历史" * 50, "摘要" * 19_315, None, []),
        (
            "目标 Goal: keep CAS and budget safety; 进展 Progress: 已定位根因并验证单测。",
            "这是纯中文合成对话历史内容，用于验证混合语言摘要可以通过。" * 40,
            "摘要" * 19_315,
            None,
            ["short_summary", "language_shift"],
        ),
        (
            "Pure English summary body without Chinese characters. " * 20,
            "这是纯中文合成对话历史内容，用于验证语种切换仅记软诊断不硬拒。" * 40,
            "摘要" * 19_315,
            None,
            ["language_shift"],
        ),
    ],
    ids=[
        "empty",
        "whitespace_only",
        "meaningful_concise_under_80",
        "short_799_soft_only",
        "800_no_advisory",
        "mixed_language_concise",
        "english_shift_soft_only",
    ],
)
def test_quality_gate_concise_mixed_pass_and_blank_rejected(
    candidate: str,
    transcript: str,
    prev_text: str,
    expected_hard: str | None,
    expected_advisories: List[str],
) -> None:
    """有内容的短摘要、中英混合、语种切换均通过硬门（仅记软诊断），空白严格拒绝。"""
    diag_fw = new.quality_gate_diagnostics(candidate, transcript, prev_text=prev_text, enabled=True)
    diag_prod = old.check_context_summary(candidate, transcript, prev_text)
    assert diag_fw == diag_prod
    if expected_hard is None:
        assert diag_prod is None
    else:
        assert diag_prod is not None and diag_prod["code"] == expected_hard

    adv_fw = new.quality_advisory_diagnostics(candidate, transcript, prev_text=prev_text, enabled=True)
    adv_prod = old.context_summary_advisories(candidate, transcript, prev_text)
    assert adv_fw == adv_prod
    assert [a["code"] for a in adv_prod] == expected_advisories


@pytest.mark.parametrize("backend_kind", ["responses", "litellm"])
@pytest.mark.parametrize("finish_reason", ["stop", "end_turn", "completed", "", None])
def test_call_summary_llm_accepts_normal_and_missing_finish_reasons(
    monkeypatch: pytest.MonkeyPatch, backend_kind: str, finish_reason: object
) -> None:
    """主用 Responses 与 litellm 路径：缺失或正常供应商终态值均接受，不制造新硬门。"""
    from types import SimpleNamespace

    from agent.llm_system import responses_backend

    monkeypatch.setattr(old, "get_litellm_model_and_kwargs", lambda _m: ("synthetic/model", {"api_key": "k"}))
    if backend_kind == "responses":
        monkeypatch.setattr(responses_backend, "backend_for_completion_kwargs", lambda _kw: object())
        monkeypatch.setattr(responses_backend, "chat_body_from_completion_kwargs", lambda _kw, _b: ({}, "tok"))

        async def _fake_collect(_body: Any, _tok: Any, _b: Any) -> Dict[str, Any]:
            return {"choices": [{"finish_reason": finish_reason, "message": {"content": "正常概括摘要内容"}}]}

        monkeypatch.setattr(responses_backend, "collect_chat_completion", _fake_collect)
    else:
        monkeypatch.setattr(responses_backend, "backend_for_completion_kwargs", lambda _kw: None)
        monkeypatch.setattr(
            old.litellm,
            "completion",
            lambda **_kw: SimpleNamespace(
                choices=[SimpleNamespace(finish_reason=finish_reason, message=SimpleNamespace(content="正常概括摘要内容"))]
            ),
        )
    assert old._call_summary_llm("prompt", "u:synthetic/model") == "正常概括摘要内容"


@pytest.mark.parametrize("backend_kind", ["responses", "litellm"])
@pytest.mark.parametrize(
    "finish_reason",
    ["length", "max_tokens", "content_filter", "tool_calls", "incomplete", "failed", "cancelled", "canceled", "error"],
)
def test_call_summary_llm_rejects_explicit_incomplete_finish_reasons(
    monkeypatch: pytest.MonkeyPatch, backend_kind: str, finish_reason: str
) -> None:
    """主用 Responses 与 litellm 路径：仅上游明确截断/失败/取消终态抛出 IncompleteContextSummary。"""
    from types import SimpleNamespace

    from agent.llm_system import responses_backend

    monkeypatch.setattr(old, "get_litellm_model_and_kwargs", lambda _m: ("synthetic/model", {"api_key": "k"}))
    if backend_kind == "responses":
        monkeypatch.setattr(responses_backend, "backend_for_completion_kwargs", lambda _kw: object())
        monkeypatch.setattr(responses_backend, "chat_body_from_completion_kwargs", lambda _kw, _b: ({}, "tok"))

        async def _fake_collect(_body: Any, _tok: Any, _b: Any) -> Dict[str, Any]:
            return {"choices": [{"finish_reason": finish_reason, "message": {"content": "截断的半截摘要内容"}}]}

        monkeypatch.setattr(responses_backend, "collect_chat_completion", _fake_collect)
    else:
        monkeypatch.setattr(responses_backend, "backend_for_completion_kwargs", lambda _kw: None)
        monkeypatch.setattr(
            old.litellm,
            "completion",
            lambda **_kw: SimpleNamespace(
                choices=[SimpleNamespace(finish_reason=finish_reason, message=SimpleNamespace(content="截断的半截摘要内容"))]
            ),
        )
    with pytest.raises(old.IncompleteContextSummary) as exc_info:
        old._call_summary_llm("prompt", "u:synthetic/model")
    assert exc_info.value.candidate == "截断的半截摘要内容"


@pytest.mark.parametrize(
    ("terminal_event", "expected_exc"),
    [
        ({"type": "response.failed", "response": {"status": "failed", "error": {"code": "server_error"}}}, "ResponsesUpstreamError"),
        ({"type": "response.completed", "response": {"status": "cancelled"}}, "ResponsesUpstreamError"),
        ({"type": "response.cancelled", "response": {"status": "cancelled"}}, "ResponsesUpstreamError"),
        (
            {
                "type": "response.incomplete",
                "response": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
            },
            "IncompleteContextSummary",
        ),
        ({"type": "response.completed", "response": {"status": "completed"}}, None),
    ],
    ids=["response.failed", "completed_status_cancelled", "response.cancelled", "response.incomplete_max_tokens", "response.completed_ok"],
)
def test_call_summary_llm_real_responses_collect_rejects_failed_cancelled_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    terminal_event: Dict[str, Any],
    expected_exc: str | None,
) -> None:
    """经真实 responses_backend.collect_chat_completion 验证显式 failed/cancelled/incomplete 永不提交。"""
    from agent.llm_system import responses_backend

    cfg = responses_backend.ResponsesBackendConfig(
        name="synthetic_codex",
        base_url="https://synthetic.invalid",
        label="synthetic_codex",
        log_diagnostics=False,
        legacy_stream_errors=False,
    )

    async def _fake_events(_payload: Any, _token: Any, _cfg: Any):
        yield {"type": "response.output_text.delta", "delta": "合成摘要正文片段"}
        yield terminal_event

    monkeypatch.setattr(old, "get_litellm_model_and_kwargs", lambda _m: ("synthetic/model", {"api_key": "k"}))
    monkeypatch.setattr(responses_backend, "backend_for_completion_kwargs", lambda _kw: cfg)
    monkeypatch.setattr(responses_backend, "chat_body_from_completion_kwargs", lambda _kw, _b: ({"model": "synthetic/model"}, "tok"))
    monkeypatch.setattr(responses_backend, "iter_responses_events", _fake_events)

    if expected_exc is None:
        assert old._call_summary_llm("prompt", "u:synthetic/model") == "合成摘要正文片段"
    elif expected_exc == "ResponsesUpstreamError":
        with pytest.raises(responses_backend.ResponsesUpstreamError):
            old._call_summary_llm("prompt", "u:synthetic/model")
    else:
        with pytest.raises(old.IncompleteContextSummary, match="length"):
            old._call_summary_llm("prompt", "u:synthetic/model")


def test_quality_gate_consecutive_generations_soft_heuristics_and_objective_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """现役 context_policy.compact + hard-drain 路径：
    1) 38630 -> 15405（自动 hard-drain）-> 正常短摘要(<80字，手动) -> 混合/纯英文无标题摘要（自动 hard-drain）连续换代成功；
    2) 客观失败（空白/纯空格、上游截断 IncompleteContextSummary、预算不缩小、CAS 并发冲突）在手动与自动路径均拒绝且绝不换代。
    """
    import json
    from uuid import uuid4

    import redis

    from agent.conversation_system import context_policy
    from agent.conversation_system.data import compaction_diagnostics
    from agent.conversation_system.data import context_policy as persistence
    from agent.conversation_system.data import hybrid_store
    from agent.conversation_system.flops_database import FlopsDatabase
    from agent.conversation_system.flops_session import FlopsSession
    from flops_agent import Runtime
    from flops_agent.seams.database import sync_session
    from infra import redis_clients

    r = redis.Redis(decode_responses=True)
    uid = "qg-owner-" + uuid4().hex[:6]
    cid = "qg-conv-" + uuid4().hex[:10]
    model = f"{uid}:synthetic/terra"
    redis_key = f"conversation:{uid}:{cid}"

    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(context_policy, "ENABLED", True)
    monkeypatch.setattr(old, "context_compress_enabled", lambda: True)
    monkeypatch.setattr(old, "quality_gate_enabled", lambda: True)
    policy = new.CompactionPolicy(
        enabled=True,
        reserved_tail_messages=4,
        verbatim_min_tail_tokens_abs=0,
        quality_gate_enabled=True,
    )
    monkeypatch.setattr(old, "context_policy_config", lambda: (new.ProjectionConfig(), policy))
    monkeypatch.setattr(old, "model_max_input_tokens_for", lambda _m: 500_000)
    monkeypatch.setattr(old, "context_wire_safe_tokens", lambda _m: 425_125)

    next_summary: Dict[str, Any] = {"text": "摘要" * 19_315, "exc": None}  # 38,630 chars
    seen_prompts: List[str] = []

    def _fake_summary(prompt: str, _model: str) -> str:
        seen_prompts.append(prompt)
        if next_summary["exc"] is not None:
            raise next_summary["exc"]
        return str(next_summary["text"])

    monkeypatch.setattr(old, "call_context_summary", _fake_summary)

    def _synthetic_rounds(start: int, count: int, *, assistant_repeat: int = 120) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for i in range(start, start + count):
            out.append({
                "role": "user",
                "content": f"合成用户问题第 {i} 轮，包含中文上下文内容。" * 4,
                "metadata": {"timestamp": f"2026-12-25T04:{i % 60:02d}:00+00:00"},
            })
            out.append({
                "role": "assistant",
                "content": f"合成助手回答第 {i} 轮，记录阶段结论与步骤。" * assistant_repeat,
                "run_id": f"run-{i}",
            })
        return out

    db = FlopsDatabase(r)
    rt = Runtime(database=db, llm=None, session_class=FlopsSession)
    db.create_session(cid, meta={"id": cid, "model": model, "encrypted": False}, owner_id=uid)
    session = rt.load_session_sync(cid, owner_id=uid)
    for msg in _synthetic_rounds(0, 20, assistant_repeat=150):
        session.append(msg)
    sync_session(db, session)

    # 第 1 代：建立 38630 字符基线摘要
    gen1_outcome = old._run_compaction_worker_sync(
        redis_client=r,
        redis_key=redis_key,
        main_model_id=model,
        primary_system_l1_chars=0,
        tools_schema_l1_chars=0,
        request_id="manual-seed-gen1",
        force=True,
        trigger_reason="manual_compaction",
    )
    assert gen1_outcome == "ok:generation=1"
    gen1_state, gen1_active = persistence.load(uid, cid)
    assert gen1_state is not None and gen1_active is not None
    assert gen1_state["generation"] == 1
    assert len(gen1_active.summary_text) == 38_630

    # 第 2 代（自动 hard-drain）：38630 -> 15405 顺利换代
    session = rt.load_session_sync(cid, owner_id=uid)
    for msg in _synthetic_rounds(20, 10, assistant_repeat=120):
        session.append(msg)
    sync_session(db, session)

    conv_meta = context_policy.load_windowed_conversation_for_compaction(r, uid, cid)
    assert conv_meta is not None
    context_policy.attach(conv_meta, gen1_state, gen1_active)
    next_summary["text"] = "摘" * 15_405
    drained = asyncio.run(
        old.await_context_compaction_if_past_hard_limit(
            user_id=uid,
            conversation_id=cid,
            redis_client=r,
            redis_key=redis_key,
            meta=conv_meta,
            main_model_id=model,
            primary_system_l1_tokens=390_000,
            tools_schema_l1_tokens=0,
            request_id="req-hd-gen2",
            max_drain_rounds=3,
            budget_tokens=425_125,
        )
    )
    assert drained is True
    assert "38630 characters" in seen_prompts[-1]
    assert "4000–10000 characters" in seen_prompts[-1]
    gen2_state, gen2_active = persistence.load(uid, cid)
    assert gen2_state is not None and gen2_active is not None
    assert gen2_state["generation"] == 2
    assert gen2_active.supersedes == gen1_active.id
    gen2_task = compaction_diagnostics.list_tasks(cid)[-1]
    assert gen2_task["trigger_kind"] == "automatic"
    assert gen2_task["outcome"] == "success"
    gen2_diag = json.loads(gen2_task["diagnostics_json"])
    assert gen2_diag["length_policy"] == {
        "soft_minimum_chars": 800,
        "target_min_chars": 4_000,
        "target_max_chars": 10_000,
    }
    assert "quality_advisories" not in gen2_diag

    # 第 3 代（手动）：有内容的短摘要（<80 字、无标题格式）不再被任意 80/800 阈值误杀，顺利换代并仅记软诊断
    session = rt.load_session_sync(cid, owner_id=uid)
    for msg in _synthetic_rounds(30, 10, assistant_repeat=120):
        session.append(msg)
    sync_session(db, session)

    concise_summary = "已完成目标A与核心边界定位，保留CAS原子提交与真实预算约束，下一步合入测试。"
    assert len(concise_summary) < 80
    next_summary["text"] = concise_summary
    gen3_outcome = old._run_compaction_worker_sync(
        redis_client=r,
        redis_key=redis_key,
        main_model_id=model,
        primary_system_l1_chars=0,
        tools_schema_l1_chars=0,
        request_id="manual-gen3-concise",
        force=True,
        trigger_reason="manual_compaction",
    )
    assert gen3_outcome == "ok:generation=3"
    gen3_state, gen3_active = persistence.load(uid, cid)
    assert gen3_state is not None and gen3_active is not None
    assert gen3_state["generation"] == 3
    assert gen3_active.supersedes == gen2_active.id
    gen3_task = compaction_diagnostics.list_tasks(cid)[-1]
    assert gen3_task["trigger_kind"] == "manual"
    assert gen3_task["outcome"] == "success"
    gen3_diag = json.loads(gen3_task["diagnostics_json"])
    assert [a["code"] for a in gen3_diag["quality_advisories"]] == ["short_summary"]

    # 第 4 代（自动 hard-drain）：混合/切换语言且无 Markdown 标题的正常概括顺利换代，仅记软诊断
    session = rt.load_session_sync(cid, owner_id=uid)
    for msg in _synthetic_rounds(40, 10, assistant_repeat=120):
        session.append(msg)
    sync_session(db, session)

    conv_meta_g4 = context_policy.load_windowed_conversation_for_compaction(r, uid, cid)
    assert conv_meta_g4 is not None
    context_policy.attach(conv_meta_g4, gen3_state, gen3_active)
    next_summary["text"] = (
        "Summary: compaction keeps objective guards (blank, provider truncation, budget, CAS); "
        "soft heuristics are advisory only. 已同步结论并保留历史约束。 " * 12
    )
    drained_g4 = asyncio.run(
        old.await_context_compaction_if_past_hard_limit(
            user_id=uid,
            conversation_id=cid,
            redis_client=r,
            redis_key=redis_key,
            meta=conv_meta_g4,
            main_model_id=model,
            primary_system_l1_tokens=405_000,
            tools_schema_l1_tokens=0,
            request_id="req-hd-gen4-mixed",
            max_drain_rounds=3,
            budget_tokens=425_125,
        )
    )
    assert drained_g4 is True
    gen4_state, gen4_active = persistence.load(uid, cid)
    assert gen4_state is not None and gen4_active is not None
    assert gen4_state["generation"] == 4
    assert gen4_active.supersedes == gen3_active.id
    assert len(hybrid_store.list_conv_compactions(cid)) == 4
    gen4_diag = json.loads(compaction_diagnostics.list_tasks(cid)[-1]["diagnostics_json"])
    assert [a["code"] for a in gen4_diag["quality_advisories"]] == ["language_shift"]

    # 第 5 代（手动极致压缩 extreme_latest_run）：三类压缩入口走同一长度/软诊断规则，且客观失败不换代
    from agent.conversation_system.data import run_boundary

    session = rt.load_session_sync(cid, owner_id=uid)
    for msg in _synthetic_rounds(50, 10, assistant_repeat=120):
        session.append(msg)
    sync_session(db, session)
    reloaded_for_extreme = hybrid_store.load_merged_conversation(None, uid, cid)
    assert reloaded_for_extreme is not None
    extreme_msgs = reloaded_for_extreme["messages"]
    extreme_start = len(extreme_msgs) - 4
    run_boundary.record(
        user_id=uid,
        conversation_id=cid,
        run_id="run-extreme-latest",
        messages=extreme_msgs,
        start_exclusive_end=extreme_start,
        trigger_kind="new_run",
    )

    # 先验证极致压缩遇客观失败（上游截断）拒绝且不换代
    next_summary["text"] = ""
    next_summary["exc"] = old.IncompleteContextSummary("极致截断半截摘要", "length")
    extreme_fail = old._run_compaction_worker_sync(
        redis_client=r,
        redis_key=redis_key,
        main_model_id=model,
        primary_system_l1_chars=0,
        tools_schema_l1_chars=0,
        request_id="manual-extreme-incomplete",
        force=True,
        trigger_reason="manual_extreme_compaction",
        mode="extreme_latest_run",
    )
    assert extreme_fail == "skip:summary_incomplete"
    st_after_ex_fail, act_after_ex_fail = persistence.load(uid, cid)
    assert st_after_ex_fail is not None and act_after_ex_fail is not None
    assert st_after_ex_fail["generation"] == 4
    assert st_after_ex_fail["projection_id"] == gen4_state["projection_id"]
    assert act_after_ex_fail.id == gen4_active.id

    # 极致压缩返回有内容短摘要（<80字）：通过硬门并换代至第 5 代
    next_summary["text"] = "极致压缩有效短摘要：保留全部约束与最近运行边界。"
    next_summary["exc"] = None
    extreme_ok = old._run_compaction_worker_sync(
        redis_client=r,
        redis_key=redis_key,
        main_model_id=model,
        primary_system_l1_chars=0,
        tools_schema_l1_chars=0,
        request_id="manual-extreme-concise",
        force=True,
        trigger_reason="manual_extreme_compaction",
        mode="extreme_latest_run",
    )
    assert extreme_ok == "ok:generation=5"
    gen5_state, gen5_active = persistence.load(uid, cid)
    assert gen5_state is not None and gen5_active is not None
    assert gen5_state["generation"] == 5
    assert gen5_active.supersedes == gen4_active.id
    assert gen5_state["tail_start"] == extreme_start
    gen5_diag = json.loads(compaction_diagnostics.list_tasks(cid)[-1]["diagnostics_json"])
    assert gen5_diag["mode"] == "extreme_latest_run"
    assert [a["code"] for a in gen5_diag["quality_advisories"]] == ["short_summary"]

    # 客观失败集合（空白/纯空格、上游截断、真实预算未缩小、CAS 冲突）：手动与自动均拒绝且绝不换代
    session = rt.load_session_sync(cid, owner_id=uid)
    for msg in _synthetic_rounds(60, 10, assistant_repeat=4):
        session.append(msg)
    sync_session(db, session)

    objective_failures = (
        ("manual-empty", "", None, "empty_summary_segment", "empty_summary"),
        ("manual-whitespace", "   \n\t  ", None, "empty_summary_segment", "empty_summary"),
        (
            "manual-incomplete",
            "",
            old.IncompleteContextSummary("半截被截断的摘要" * 100, "length"),
            "summary_incomplete",
            "summary_incomplete",
        ),
        (
            "manual-budget-no-reduction",
            "超长摘要导致压后不降反升" * 1_200,
            None,
            "post_compaction_no_reduction",
            "post_compaction_no_reduction",
        ),
    )
    for req_id, payload, exc, expected_reason, expected_code in objective_failures:
        next_summary["text"] = payload
        next_summary["exc"] = exc
        outcome = old._run_compaction_worker_sync(
            redis_client=r,
            redis_key=redis_key,
            main_model_id=model,
            primary_system_l1_chars=0,
            tools_schema_l1_chars=0,
            request_id=req_id,
            force=True,
            trigger_reason="manual_compaction",
        )
        assert outcome == f"skip:{expected_reason}"
        cur_state, cur_active = persistence.load(uid, cid)
        assert cur_state is not None and cur_active is not None
        assert cur_state["generation"] == 5
        assert cur_state["projection_id"] == gen5_state["projection_id"]
        assert cur_active.id == gen5_active.id
        latest_task = compaction_diagnostics.list_tasks(cid)[-1]
        assert latest_task["outcome"] == "failure"
        assert latest_task["failure_reason"] == expected_reason
        assert json.loads(latest_task["diagnostics_json"])["code"] == expected_code

    # 客观失败：自动 hard-drain 遇上游截断 -> 返回 False，单轮短路且不换代
    next_summary["text"] = ""
    next_summary["exc"] = old.IncompleteContextSummary("截断摘要" * 100, "length")
    conv_meta_bad = context_policy.load_windowed_conversation_for_compaction(r, uid, cid)
    assert conv_meta_bad is not None
    context_policy.attach(conv_meta_bad, gen5_state, gen5_active)
    calls_before_bad_hd = len(seen_prompts)
    drained_bad = asyncio.run(
        old.await_context_compaction_if_past_hard_limit(
            user_id=uid,
            conversation_id=cid,
            redis_client=r,
            redis_key=redis_key,
            meta=conv_meta_bad,
            main_model_id=model,
            primary_system_l1_tokens=424_000,
            tools_schema_l1_tokens=0,
            request_id="req-hd-incomplete",
            max_drain_rounds=3,
            budget_tokens=425_125,
        )
    )
    assert drained_bad is False
    assert len(seen_prompts) == calls_before_bad_hd + 1

    # 客观失败：原子 CAS 冲突 -> skip:concurrent_generation 且不换代
    next_summary["text"] = "简短有效摘要，用于验证 CAS 冲突保护。"
    next_summary["exc"] = None
    with monkeypatch.context() as mp:
        mp.setattr(persistence, "compare_and_swap", lambda *_a, **_k: False)
        cas_outcome = old._run_compaction_worker_sync(
            redis_client=r,
            redis_key=redis_key,
            main_model_id=model,
            primary_system_l1_chars=0,
            tools_schema_l1_chars=0,
            request_id="manual-cas-conflict",
            force=True,
            trigger_reason="manual_compaction",
        )
    assert cas_outcome == "skip:concurrent_generation"

    final_state, final_active = persistence.load(uid, cid)
    assert final_state is not None and final_active is not None
    assert final_state["generation"] == 5
    assert final_state["projection_id"] == gen5_state["projection_id"]
    assert final_active.id == gen5_active.id
    assert len(hybrid_store.list_conv_compactions(cid)) == 5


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



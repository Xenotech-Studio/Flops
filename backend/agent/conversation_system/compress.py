"""
对话上下文压缩：产品适配层。与逐条 Redis 历史共存；仅影响发给 LLM 的 messages 投影。

机制已下沉到框架 ``flops_agent.engine.compaction``（读时投影分级裁剪 + 压缩触发/切分点
规划 + active 摘要的 repair/rehome + 质量门），本文件只剩三类东西：

1. **配置读取**：``config.py`` → 框架的 ``ProjectionConfig`` / ``CompactionPolicy``
   （本站的策略数字，见 :func:`_projection_config` / :func:`_compaction_policy`）。
2. **产品数据/路由**：模型上下文窗口的多级解析（Admin 参数表 → 资源节点上报 → 人工权威表 →
   litellm → 默认，见 :func:`model_max_input_tokens_for`）、总结调用的实际 LLM 路由
   （多 provider / BYOK / 代理 env，见 :func:`_call_summary_llm`）。
3. **持久化编排**：加密 K_conv 传递、并发去重、异步调度、硬上限排空。
   代际状态由 SQLite 原子提交，旧 Redis 接口保留兼容。

对外公开函数的签名与语义保持不变（``flops_runner.py`` / ``agent/tools/__init__.py`` /
``admin_system/api.py`` 三处调用方不必跟着改）。

工具结果软裁剪（L1）：仅影响发给主模型与压缩摘要的 tool 文本，Redis 仍存全文。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union, cast

import litellm

if TYPE_CHECKING:
    from litellm import Choices, ModelResponse

from flops_agent.engine import compaction as _compaction
from flops_agent.engine.stable_compaction import STATE_KEY
from . import context_policy
from flops_agent.seams.compaction_store import CompactionRecord as _CompactionRecord

from agent.llm_system.auxiliary_model import (
    temperature_kwargs,
    auxiliary_task_litellm_bundle,
    get_litellm_model_and_kwargs,
)
from agent.llm_system import responses_backend
from agent.llm_system.context_window import (
    MODEL_CONTEXT_CACHE,
    default_context_window_info,
    model_context_window_info,
)
from agent.llm_system.proxy_config import llm_proxy_env_for_model
from agent.llm_system.visual_widget_wire import (
    strip_show_visual_widget_code,
    strip_show_visual_widget_code_in_text,
)
from agent.conversation_system.store import (
    append_compaction_record_and_set_active,
    parse_conversation_key,
    update_root_meta_active_summary_id,
)
from agent.conversation_system.data import hybrid_store as _hybrid
from agent.conversation_system.data import compaction_diagnostics
from agent.conversation_system.data import context_policy as _context_policy_store
from agent.conversation_system.message_metadata import format_message_metadata

logger = logging.getLogger(__name__)


def load_merged_conversation(redis_client: Any, conv_key: str) -> Optional[Dict[str, Any]]:
    """读合并态对话 —— 已从 legacy Redis message:* 切到 SQLite（hybrid_store，SoT）。

    保留 ``(redis_client, conv_key)`` 签名让既有调用零改动；内部解析 uid/cid 后走
    ``hybrid_store.load_merged_conversation``（SQLite canonical + Redis conv 缓存）。
    """
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return None
    uid, cid = parsed
    return _hybrid.load_merged_conversation(redis_client, uid, cid)


_DEFAULT_LOAD_MERGED_CONVERSATION = load_merged_conversation

try:
    import config as _flops_config
except ImportError:
    _flops_config = None


def _cfg_bool(name: str, default: bool) -> bool:
    if _flops_config is None:
        return default
    v = getattr(_flops_config, name, default)
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return default


def _cfg_int(name: str, default: int) -> int:
    if _flops_config is None:
        return default
    v = getattr(_flops_config, name, default)
    try:
        return max(1, int(v))
    except (TypeError, ValueError):
        return default


def _cfg_int_nonneg(name: str, default: int = 0) -> int:
    if _flops_config is None:
        return default
    v = getattr(_flops_config, name, default)
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return default


def _cfg_num(name: str, default: float) -> float:
    if _flops_config is None:
        return default
    v = getattr(_flops_config, name, default)
    try:
        return float(v)
    except (TypeError, ValueError):
        return default

# 摘要 system tag / reinject tag / from-scratch prompt 的唯一真相在框架（本文件与
# flops_agent.engine.compaction 的对照测试逐字比对过这三个常量）；这里只起别名，
# 避免两份拷贝将来悄悄分叉。
SUMMARY_SYSTEM_TAG = _compaction.SUMMARY_SYSTEM_TAG
REINJECT_SYSTEM_TAG = _compaction.REINJECT_SYSTEM_TAG
_FROM_SCRATCH_PROMPT = _compaction.FROM_SCRATCH_SUMMARY_PROMPT


def _projection_config() -> _compaction.ProjectionConfig:
    """当前 config.py 快照 → 框架的读时投影/权重原语配置。每次现读——与旧实现一样，
    config.py 改动不必重启进程也能反映（uvicorn --reload 本身会因文件变化重启，这里
    只是不额外引入"只在导入时读一次"的缓存假设）。"""
    return _compaction.ProjectionConfig(
        cjk_chars_per_token=_tok_cjk_chars_per_token(),
        latin_chars_per_token=_tok_latin_chars_per_token(),
        image_tokens=_tok_image_tokens(),
        safety_margin=_tok_safety_margin(),
        global_calibration=_tok_global_calibration(),
        tool_soft_trim_enabled=tool_soft_trim_enabled(),
        tool_soft_trim_max_chars=tool_soft_trim_max_chars(),
        tool_soft_trim_head_chars=tool_soft_trim_head_chars(),
        tool_soft_trim_tail_chars=tool_soft_trim_tail_chars(),
        tool_soft_trim_exempt_names=frozenset(tool_soft_trim_exempt_names()),
        proj_recency_grading_enabled=proj_recency_grading_enabled(),
        proj_recent_tool_full_count=proj_recent_tool_full_count(),
        proj_recent_tool_full_max_chars=proj_recent_tool_full_max_chars(),
        proj_tool_stub_after_count=proj_tool_stub_after_count(),
        proj_tool_stub_min_chars=proj_tool_stub_min_chars(),
        proj_recent_image_keep=proj_recent_image_keep(),
        user_msg_soft_trim_enabled=user_msg_soft_trim_enabled(),
        user_msg_soft_trim_max_chars=user_msg_soft_trim_max_chars(),
        user_latest_msg_min_chars=user_latest_msg_min_chars(),
        user_soft_trim_exempt_field="isMeta",
        toolcall_args_soft_trim_enabled=toolcall_args_soft_trim_enabled(),
        toolcall_args_soft_trim_max_chars=toolcall_args_soft_trim_max_chars(),
        sanitize_tool_content=strip_show_visual_widget_code,
        sanitize_tool_text=strip_show_visual_widget_code_in_text,
    )


def _compaction_policy() -> _compaction.CompactionPolicy:
    """当前 config.py 快照 → 框架的压缩触发/切分阈值配置。"""
    return _compaction.CompactionPolicy(
        enabled=context_compress_enabled(),
        verbatim_min_tokens=verbatim_min_tokens(),
        verbatim_max_tokens_abs=_cfg_int("FLOPS_CONTEXT_COMPRESS_VERBATIM_MAX_TOKENS", 64_000),
        verbatim_hard_max_tokens_abs=_cfg_int("FLOPS_CONTEXT_COMPRESS_VERBATIM_HARD_MAX_TOKENS", 80_000),
        verbatim_min_tail_tokens_abs=_cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_TOKENS", 20_000),
        verbatim_min_tail_messages=verbatim_min_tail_messages(),
        max_window_fraction=max_window_fraction(),
        min_window_fraction=min_window_fraction(),
        small_window_floor_tokens=small_window_floor(),
        ignore_system_overhead=context_compress_ignore_system_overhead(),
        reserved_tail_messages=reserved_tail_messages(),
        quality_gate_enabled=quality_gate_enabled(),
        max_output_tokens=max_output_tokens(),
        max_transcript_chars=max_transcript_chars_for_summary(),
        reinject_tool_results_count=reinject_tool_results_count(),
        reinject_budget_chars=reinject_budget_chars(),
        verbatim_min_chars=verbatim_min_chars(),
        verbatim_max_chars=verbatim_max_chars_limit(),
        verbatim_hard_max_chars=verbatim_hard_max_chars(),
        verbatim_min_tail_chars=verbatim_min_tail_chars(),
    )


def _window_usable(model_id: Optional[str]) -> int:
    """喂给框架 ``window_usable`` 参数的原始窗口值（未经 small_window_floor 过滤——框架
    内部自己会过滤，这里传原值即可，避免两处各滤一遍）。"""
    if not model_id:
        return 0
    return model_max_input_tokens_for(model_id)


def context_compress_enabled() -> bool:
    return _cfg_bool("FLOPS_CONTEXT_COMPRESS_ENABLED", False)


def verbatim_min_chars() -> int:
    """L1 合计（主 system + 摘要注入 + 消息尾）目标下限字符数；默认 8000。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_CHARS", 8_000))


def verbatim_max_chars_limit() -> int:
    """软上限：L1 合计超过则触发（异步）压缩。未配置或非法时默认 100000。"""
    if _flops_config is None:
        return 100_000
    v = getattr(_flops_config, "FLOPS_CONTEXT_COMPRESS_VERBATIM_MAX_CHARS", 100_000)
    try:
        mx = int(v)
    except (TypeError, ValueError):
        mx = 100_000
    if mx <= 0:
        mx = 100_000
    return mx


def verbatim_hard_max_chars() -> int:
    """
    硬上限：L1 合计超过则须等待压缩完成后再继续主请求。
    未配置时默认 软上限 + 50000；非法或 ≤ 软上限时抬到 软上限 + 1。
    """
    soft = verbatim_max_chars_limit()
    if _flops_config is None:
        return max(soft + 1, soft + 50_000)
    v = getattr(_flops_config, "FLOPS_CONTEXT_COMPRESS_VERBATIM_HARD_MAX_CHARS", None)
    if v is None:
        return max(soft + 1, soft + 50_000)
    try:
        h = int(v)
    except (TypeError, ValueError):
        h = soft + 50_000
    if h <= soft:
        h = soft + 1
    return h


def verbatim_bounds() -> Tuple[int, int]:
    """返回 (MIN, 软上限 MAX)，且保证 MAX > MIN。切分与 repair 区间均对软上限。"""
    mn = verbatim_min_chars()
    mx = verbatim_max_chars_limit()
    if mx <= mn:
        mx = mn + 1
    return mn, mx


def verbatim_min_tail_chars() -> int:
    """verbatim 尾部（tool 对齐后）至少保留的 L1 字符数；0 表示不启用。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_CHARS", 0))


def verbatim_min_tail_messages() -> int:
    """verbatim 尾部至少保留的 canonical 消息条数（任意 role）；0 表示不启用。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_MESSAGES", 0))


def reserved_tail_messages() -> int:
    """
    压缩选点的起点：保留最近 N 条原文消息的边界（默认 10），工具调用与结果按协议对齐时
    只会多留不会少留。选点只从这里往更早方向找（见 flops_agent stable_compaction
    ``choose_recent_boundary``）：起点合计已达窗口 × min_window_fraction 目标就选起点；
    否则逐条多留原文、在再多留一条就超目标时停。旧摘要覆盖范围之内不回退。
    """
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_RESERVED_TAIL_MSGS", 10))


def reinject_tool_results_count() -> int:
    """build LLM messages 时从已压缩区追加注入的最近 tool 结果条数；0 关闭。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_REINJECT_TOOL_READS", 6))


def reinject_budget_chars() -> int:
    """re-inject 块的字符预算（系统消息）。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_REINJECT_BUDGET_CHARS", 24_000))


def quality_gate_enabled() -> bool:
    """生成的新摘要要不要过质量门（语言/长度/跳针）才允许 set active。"""
    return _cfg_bool("FLOPS_CONTEXT_COMPRESS_QUALITY_GATE_ENABLED", True)


def max_output_tokens() -> int:
    """压缩调用的 max_tokens；默认 16384（主模型可承受）。"""
    return max(512, _cfg_int("FLOPS_CONTEXT_COMPRESS_MAX_OUTPUT_TOKENS", 16_384))


def max_transcript_chars_for_summary() -> int:
    """
    兼容旧配置读取。稳定压缩不再把这个固定字符数当作本地拒绝阈值；它会先发送完整摘要
    输入，只有供应商明确报告上下文超限时才按完整消息/工具配对边界递归分段。
    """
    return max(20_000, _cfg_int("FLOPS_CONTEXT_COMPRESS_MAX_TRANSCRIPT_CHARS", 80_000))


# --- 摘要质量检测（gates） ---

def _quality_gate_check(
    summary_text: str,
    transcript: str,
    *,
    prev_text: str = "",
    length_policy: _compaction.SummaryLengthPolicy = _compaction.DEFAULT_SUMMARY_LENGTH_POLICY,
) -> Optional[str]:
    """返回 None 表示通过；否则返回失败原因字符串（写日志用）。检测规则见
    ``flops_agent.engine.compaction.quality_gate_check``：共用长度地板 / 语言突变。"""
    return _compaction.quality_gate_check(
        summary_text,
        transcript,
        prev_text=prev_text,
        enabled=quality_gate_enabled(),
        length_policy=length_policy,
    )


def context_compress_verbatim_bounds() -> Dict[str, int]:
    """供管理接口等读取生效区间。"""
    mn, mx = verbatim_bounds()
    return {
        "verbatim_min_chars": mn,
        "verbatim_max_chars": mx,
        "verbatim_hard_max_chars": verbatim_hard_max_chars(),
        "verbatim_min_tail_chars": verbatim_min_tail_chars(),
        "verbatim_min_tail_messages": verbatim_min_tail_messages(),
    }


def context_compress_ignore_system_overhead() -> bool:
    """压缩策略判定是否忽略每请求固定系统开销（主 system + tools schema）。

    默认 True：band 选档 / 切分点 / 排空触发都只对『摘要注入 + verbatim 尾』这个
    会话内在量衡量，不把随『打开的工具包』动态变化的固定开销算进去——否则边界随工具包
    抖动，且固定开销 + min-tail 地板一旦逼近 soft 上限会让 repair 永远选不出 active 摘要
    （= 永久全量 verbatim → 同步摘要打满 → 卡死）。阈值因此应理解为『会话历史投影预算』。
    仅影响**判定**；真实发给 LLM 的 messages 内容不受影响。

    百分比方案下默认 False：阈值是『整 prompt vs 模型窗口上限』占比，system 本就占着窗口
    不应被排除；且百分比触发线（窗口×0.66）远高于 固定开销+min-tail，旧『逼近 soft 卡死』
    问题在大窗口下不复存在。
    """
    return _cfg_bool("FLOPS_CONTEXT_COMPRESS_IGNORE_SYSTEM_OVERHEAD", False)


def _approx_tokens_from_chars(chars: int) -> int:
    """**回退**口径：只拿得到字符数（无原文）时，把固定开销粗折成 token（纯 latin 折算，
    对 CJK-heavy 文本会低估）。**优先**路径是在拿得到原文处直接跑 ``estimate_tokens``
    （CJK-aware），本函数仅在未传 token 估值时兜底。"""
    return _projection_config().approx_tokens_from_chars(chars)


# Preserve the existing cache handle for diagnostics/tests; provenance is cached with tokens.
_MODEL_MAX_INPUT_CACHE = MODEL_CONTEXT_CACHE


def ring_model_max_input_tokens_default() -> int:
    """Configured fallback shared by budgeting and the model settings payload."""
    return default_context_window_info()["tokens"]


def model_max_input_tokens_for(model_id: Optional[str]) -> int:
    """Actual input budget; the settings page exposes this same resolver's provenance."""
    return model_context_window_info(model_id)["tokens"]


def _prepare_context_message(message: Dict[str, Any]) -> Dict[str, Any]:
    """按需解密被回补的原文；只改投影副本，不把明文写回 canonical 历史。"""
    from agent.crypto_system.crypto_context import get_active_kconv
    from agent.conversation_system.message_crypto import ENCRYPTED_FIELDS, decrypt_message_for_use

    from agent.conversation_system.task_events import project_agent_wait_notification, project_encrypted_wait_notification
    from agent.conversation_system.agent_run_crypto import active_agent_run_crypto, message_scope

    marker = message_scope(message)
    if marker is not None:
        from infra.redis_clients import redis_client_user

        active = active_agent_run_crypto.get()
        rid = message.get("run_id")
        if active is None or not isinstance(rid, str):
            raise PermissionError("Protected message requires a keyed Agent run")
        prior = active.prior(marker, rid)
        # Read a copy so decrypted history never replaces a canonical storage row.
        return prior.open(message, redis_client_user)

    encrypted_fields = [(plain, cipher) for plain, cipher in ENCRYPTED_FIELDS if message.get(cipher)]
    key = get_active_kconv()
    if not encrypted_fields:
        return project_agent_wait_notification(project_encrypted_wait_notification(message, key))
    if key is None:
        raise ValueError("K_conv missing while preparing context history")
    source = {k: v for k, v in message.items() if not (k.endswith("_ciphertext") and v is None)}
    # 沿用普通历史读取的逐字段失败标记：损坏字段显式标记不可读，不能按空文本计量。
    return project_encrypted_wait_notification(decrypt_message_for_use(source, key), key)


def context_wire_safe_tokens(model_id: Optional[str]) -> int:
    """窗口选择、逐步排空和最终请求闸使用同一安全预算。"""
    return max(1, int(verbatim_hard_max_tokens(model_id) * 0.895))


def context_policy_config() -> Tuple[_compaction.ProjectionConfig, _compaction.CompactionPolicy]:
    """Product parameters shared with the atomic generation adapter."""
    return _projection_config(), _compaction_policy()


def prepare_context_history_message(message: Dict[str, Any]) -> Dict[str, Any]:
    """Prepare a copy through the existing authorized message decryption boundary."""
    return _prepare_context_message(message)


def call_context_summary(prompt: str, model_id: str) -> str:
    """Use the existing summary routing, output limit and completion checks."""
    return _call_summary_llm(prompt, model_id)


def check_context_summary(
    summary: str,
    transcript: str,
    previous: str,
    *,
    length_policy: _compaction.SummaryLengthPolicy = _compaction.DEFAULT_SUMMARY_LENGTH_POLICY,
) -> Optional[Dict[str, Union[str, int, float]]]:
    """Share the hard quality gate (empty/whitespace only) with the generation transaction."""
    return _compaction.quality_gate_diagnostics(
        summary,
        transcript,
        prev_text=previous,
        enabled=quality_gate_enabled(),
        length_policy=length_policy,
    )


def context_summary_advisories(
    summary: str,
    transcript: str,
    previous: str,
    *,
    length_policy: _compaction.SummaryLengthPolicy = _compaction.DEFAULT_SUMMARY_LENGTH_POLICY,
) -> List[Dict[str, Union[str, int, float]]]:
    """Non-blocking soft quality heuristics (short_summary / language_shift)."""
    return _compaction.quality_advisory_diagnostics(
        summary,
        transcript,
        prev_text=previous,
        enabled=quality_gate_enabled(),
        length_policy=length_policy,
    )


def prepare_context_projection(
    conversation: Dict[str, Any],
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    *,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
    format_metadata: Optional[Callable[[Dict[str, Any]], str]] = None,
    model_id: Optional[str] = None,
    backfill: bool = True,
) -> _compaction.ContextProjection:
    """解密、选窗、构造和计量共用一个结果；摘要覆盖边界始终保持原值。"""
    raw = conversation.get("messages")
    messages: Sequence[Dict[str, Any]] = (
        cast(Sequence[Dict[str, Any]], raw)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes))
        else []
    )
    active = _get_active_summary(conversation)
    model = model_id or str(conversation.get("model") or "") or None
    primary = primary_system_l1_tokens if primary_system_l1_tokens is not None else _approx_tokens_from_chars(primary_system_l1_chars)
    tools = tools_schema_l1_tokens if tools_schema_l1_tokens is not None else _approx_tokens_from_chars(tools_schema_l1_chars)
    if context_policy.ENABLED and conversation.get(STATE_KEY):
        return context_policy.project(conversation,
            fixed_overhead_tokens=max(0, primary) + max(0, tools),
            format_metadata=format_metadata or _default_format_metadata)
    return _compaction.build_context_projection(
        _projection_config(), messages, _record_from_dict(active) if active else None,
        format_metadata=format_metadata or _default_format_metadata,
        min_tail_tokens=verbatim_min_tail_tokens(model) if backfill else 0,
        min_tail_messages=verbatim_min_tail_messages() if backfill else 0,
        max_total_tokens=context_wire_safe_tokens(model),
        fixed_overhead_tokens=max(0, primary) + max(0, tools),
        prepare_message=_prepare_context_message,
        reinject_tool_results_count=reinject_tool_results_count(),
        reinject_budget_chars=reinject_budget_chars(),
        hard_max_chars=verbatim_hard_max_chars(),
    )


def combined_projection_decision_tokens(
    conversation: Dict[str, Any],
    primary_system_l1_chars: int,
    tools_schema_l1_chars: int,
    *,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
    format_metadata: Optional[Callable[[Dict[str, Any]], str]] = None,
    model_id: Optional[str] = None,
) -> int:
    """按实际选窗构造计量；包含回补原文、恢复工具结果及消息结构开销。"""
    projection = prepare_context_projection(
        conversation, primary_system_l1_chars, tools_schema_l1_chars,
        primary_system_l1_tokens=primary_system_l1_tokens,
        tools_schema_l1_tokens=tools_schema_l1_tokens,
        format_metadata=format_metadata, model_id=model_id,
    )
    return projection.total_tokens


def refresh_compaction_state_from_redis(
    redis_client: Any,
    redis_key: str,
    conversation: Dict[str, Any],
) -> bool:
    """
    仅从 Redis 刷新 context_summaries / active_context_summary_id 到内存 conversation；
    **不**覆盖 messages（避免未落库的新消息丢失）。
    """
    parsed = parse_conversation_key(redis_key)
    if not parsed:
        return False
    if context_policy.ENABLED and context_policy.refresh(*parsed, conversation):
        return True
    fresh = _hybrid.load_conversation_meta(redis_client, *parsed)
    if not fresh:
        return False
    return apply_compaction_snapshot(conversation, fresh)


def apply_compaction_snapshot(conversation: Dict[str, Any], fresh: Dict[str, Any]) -> bool:
    """一起采用摘要指针与归档；读写交错造成的暂时不完整快照留到下次刷新。"""
    current_state = conversation.get(STATE_KEY)
    incoming_state = fresh.get(STATE_KEY)
    if context_policy.ENABLED and current_state:
        # A stale Redis/root snapshot must not tear or rewind an atomic generation.
        if not incoming_state or incoming_state.get("projection_id") != current_state.get("projection_id"):
            return False
    summaries = fresh.get("context_summaries")
    if not isinstance(summaries, list):
        return False
    summaries = cast(List[Any], summaries)
    active_id = fresh.get("active_context_summary_id")
    if incoming_state and incoming_state.get("active_summary_id") != active_id:
        return False
    if active_id and not any(
        isinstance(rec, dict) and cast(Dict[str, Any], rec).get("id") == active_id
        for rec in summaries
    ):
        return False
    conversation["context_summaries"] = summaries
    conversation["active_context_summary_id"] = active_id
    if incoming_state:
        conversation[STATE_KEY] = incoming_state
    return True


def build_context_projection_l1_for_api(
    conversation: Dict[str, Any],
    *,
    primary_system_l1_chars: Optional[int] = None,
    tools_schema_l1_chars: Optional[int] = None,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
    model_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    只读：计算当前会话在「进主模型 L1 口径」下的投影规模，供 GET 会话等 JSON 附加字段。
    不参与 Redis 持久化；与 chat_stream 中 build_llm_messages_with_context_projection 的口径一致
    （不调用 repair，避免在只读 API 上改写会话）。

    chat_stream 首条主 system / tools JSON 的字符数由 server 估算（_estimate_chat_*），经
    primary_system_l1_chars / tools_schema_l1_chars 传入。两者 char 与 token 双口径**都**并入
    total（四项求和）—— 此前 token 口径只算 summary+tail，漏了 system+tools，是环显著偏低的回归。
    传 None 表示该项未能估算，按 0 计且不写对应 char 字段（token 字段恒写 0）。
    """
    fmt = _default_format_metadata
    bounds = context_compress_verbatim_bounds()
    enabled = context_compress_enabled()

    prim_chars = int(primary_system_l1_chars or 0)
    tools_chars = int(tools_schema_l1_chars or 0)
    prim_tokens = int(primary_system_l1_tokens) if primary_system_l1_tokens is not None else _approx_tokens_from_chars(prim_chars)
    tools_tokens = int(tools_schema_l1_tokens) if tools_schema_l1_tokens is not None else _approx_tokens_from_chars(tools_chars)
    projection = prepare_context_projection(
        conversation, prim_chars, tools_chars,
        primary_system_l1_tokens=prim_tokens, tools_schema_l1_tokens=tools_tokens,
        format_metadata=fmt, model_id=model_id,
    )
    tail_chars = projection.tail_chars
    tail_tokens = projection.tail_tokens
    summary_injection = projection.summary_chars
    summary_injection_tok = projection.summary_tokens
    total_projection = prim_chars + tools_chars + tail_chars + summary_injection + projection.reinject_chars
    total_projection_tok = projection.total_tokens

    out: Dict[str, Any] = {
        "compress_enabled": enabled,
        "verbatim_tail_l1_chars": tail_chars,
        "verbatim_min_chars": bounds["verbatim_min_chars"],
        "verbatim_max_chars": bounds["verbatim_max_chars"],
        "verbatim_hard_max_chars": bounds["verbatim_hard_max_chars"],
        "verbatim_min_tail_chars": bounds["verbatim_min_tail_chars"],
        "verbatim_min_tail_messages": bounds["verbatim_min_tail_messages"],
        "summary_injection_l1_chars": summary_injection,
        "tools_schema_l1_chars": tools_chars,
        "total_projection_l1_chars": total_projection,
        # —— token 口径（判定真正依据）——
        "decision_unit": "token",
        "verbatim_tail_tokens": tail_tokens,
        "verbatim_max_tokens": verbatim_max_tokens_limit(model_id),
        "verbatim_hard_max_tokens": verbatim_hard_max_tokens(model_id),
        "verbatim_min_tail_tokens": verbatim_min_tail_tokens(model_id),
        "summary_injection_tokens": summary_injection_tok,
        "primary_system_tokens": prim_tokens,
        "tools_schema_tokens": tools_tokens,
        "total_projection_tokens": total_projection_tok,
        # 模型上下文窗口（输入侧）。环形进度的分母用它——环 = (system+messages) / 模型承载力。
        # 与压缩判定用的 verbatim_hard_max_tokens 是两套口径：前者看『还能装多少』，后者决定何时压缩。
        "model_max_input_tokens": model_max_input_tokens_for(model_id),
    }
    # primary_system_l1_chars 仅在估出时写（与历史一致；None 表示未估算）。
    if primary_system_l1_chars is not None:
        out["primary_system_l1_chars"] = int(primary_system_l1_chars)
    return out


def tool_soft_trim_enabled() -> bool:
    """是否对 role=tool 的 content 做头尾保留、中间省略（主模型与压缩摘要均适用）。"""
    return _cfg_bool("FLOPS_TOOL_SOFT_TRIM_ENABLED", True)


def tool_soft_trim_max_chars() -> int:
    return max(200, _cfg_int("FLOPS_TOOL_SOFT_TRIM_MAX_CHARS", 4000))


def tool_soft_trim_head_chars() -> int:
    return max(0, _cfg_int("FLOPS_TOOL_SOFT_TRIM_HEAD_CHARS", 1500))


def tool_soft_trim_tail_chars() -> int:
    return max(0, _cfg_int("FLOPS_TOOL_SOFT_TRIM_TAIL_CHARS", 1500))


def tool_soft_trim_exempt_names() -> Set[str]:
    """豁免集合里的 tool 结果**不做**软裁剪——典型 doc_read：其全文是 agent 后续 doc_edit_as_md
    拼 old_string / prefix / suffix 的唯一可信源；中间被省略后 agent 只能凭头尾「脑补」中段，
    给出的 old_string 跟实际文档对不上，整条编辑链路断在 server 端 not-found。
    覆盖：`FLOPS_TOOL_SOFT_TRIM_EXEMPT_TOOLS=doc_read,doc_paper_read,...`（逗号分隔）。"""
    raw = os.environ.get(
        "FLOPS_TOOL_SOFT_TRIM_EXEMPT_TOOLS",
        "doc_read,doc_paper_read",
    )
    return {n.strip() for n in raw.split(",") if n.strip()}


def proj_recency_grading_enabled() -> bool:
    return _cfg_bool("FLOPS_CONTEXT_PROJ_RECENCY_GRADING", True)


def proj_recent_tool_full_count() -> int:
    """尾部最近 N 条 tool 结果走大预算档；0 关闭 full 档。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_PROJ_RECENT_TOOL_FULL_COUNT", 3))


def proj_recent_tool_full_max_chars() -> int:
    """full 档软裁剪预算（须 ≥ 标准档，否则退回标准档）。"""
    return max(
        tool_soft_trim_max_chars(),
        _cfg_int("FLOPS_CONTEXT_PROJ_RECENT_TOOL_MAX_CHARS", 16_000),
    )


def proj_tool_stub_after_count() -> int:
    """从尾部数，第 N 条之后的 tool 结果降为一行占位；0 关闭 stub 档。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_PROJ_TOOL_STUB_AFTER_COUNT", 24))


def proj_tool_stub_min_chars() -> int:
    """原文短于此值的 tool 结果即便落在 stub 档也原样保留（占位比正文还长没意义）。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_PROJ_TOOL_STUB_MIN_CHARS", 400))


def proj_recent_image_keep() -> int:
    """投影里保留为活图的最近图片张数；其余替换为文本占位。负值=不处理。"""
    return _cfg_int("FLOPS_CONTEXT_PROJ_RECENT_IMAGE_KEEP", 2)


# --- user 消息 / tool_call 参数 读时软裁（与 tool 结果分级同思路，补齐"非 tool 内容无裁剪路径"的洞）---

def user_msg_soft_trim_enabled() -> bool:
    """是否对 role=user 的文本做"留头尾、中段省略"读时软裁（原文落库不变）。"""
    return _cfg_bool("FLOPS_USER_MSG_SOFT_TRIM_ENABLED", True)


def user_msg_soft_trim_max_chars() -> int:
    """regime A：历史(非最新)user 消息软裁预算。默认 600——短意图天然不触发，只削大粘贴。"""
    return max(0, _cfg_int_nonneg("FLOPS_USER_MSG_SOFT_TRIM_MAX_CHARS", 600))


def user_latest_msg_min_chars() -> int:
    """regime B：最新一条 user 消息无论剩余预算多紧也至少保留的字符数（地板）。默认 4000。"""
    return max(0, _cfg_int_nonneg("FLOPS_USER_LATEST_MSG_MIN_CHARS", 4_000))


def toolcall_args_soft_trim_enabled() -> bool:
    """是否对 assistant tool_call 的 arguments 做读时软裁（id/name/配对保留）。"""
    return _cfg_bool("FLOPS_TOOLCALL_ARGS_SOFT_TRIM_ENABLED", True)


def toolcall_args_soft_trim_max_chars() -> int:
    """assistant tool_call 参数软裁预算。默认 4000——防 write_file/doc_edit 贴大块占满尾部。"""
    return max(0, _cfg_int("FLOPS_TOOLCALL_ARGS_SOFT_TRIM_MAX_CHARS", 4_000))


def _tok_cjk_chars_per_token() -> float:
    return max(0.5, float(_cfg_num("FLOPS_TOK_CJK_CHARS_PER_TOKEN", 1.5)))


def _tok_latin_chars_per_token() -> float:
    return max(1.0, float(_cfg_num("FLOPS_TOK_LATIN_CHARS_PER_TOKEN", 4.0)))


def _tok_image_tokens() -> int:
    return max(0, _cfg_int_nonneg("FLOPS_TOK_IMAGE_TOKENS", 1500))


def _tok_safety_margin() -> float:
    return max(1.0, float(_cfg_num("FLOPS_TOK_SAFETY_MARGIN", 1.25)))


def _tok_global_calibration() -> float:
    return max(0.1, float(_cfg_num("FLOPS_TOK_GLOBAL_CALIBRATION", 1.0)))


def estimate_tokens(text: str) -> int:
    """CJK 感知的 token 估算（× 安全系数 × 全局校准）。空串 → 0。"""
    return _projection_config().estimate_tokens(text)


def token_estimation_parameters() -> Dict[str, float]:
    """Freeze numeric estimator weights once per request, without projecting history."""
    return {"cjk_chars_per_token": _tok_cjk_chars_per_token(),
            "latin_chars_per_token": _tok_latin_chars_per_token(),
            "safety_margin": _tok_safety_margin(),
            "global_calibration": _tok_global_calibration()}


def emergency_trim_wire_messages(
    messages: List[Dict[str, Any]], *, max_chars_per_field: int = 8_000,
) -> Tuple[List[Dict[str, Any]], int]:
    """最后一道 context fail-safe：只裁最终 wire、绝不改写历史。

    正常 L1 投影会保留 ``doc_read`` 等工具全文，保障后续编辑可按原文定位；但当
    硬闸已经无法把 canonical history 压到安全线内时，这个保证必须让位于“不发一个
    注定超窗的请求”。此处连同豁免 tool 一起做头尾截断，消息 / tool-call 配对及图片
    块保持不变。调用方必须随后重新计量；仍超安全预算则拒绝请求。
    """
    cap = max(256, int(max_chars_per_field))

    def _trim_content(value: Any) -> Tuple[Any, bool]:
        if isinstance(value, str):
            trimmed = _compaction.middle_omit_trim(value, cap)
            return trimmed, trimmed != value
        if isinstance(value, list):
            out: List[Any] = []
            changed = False
            for block_raw in cast(List[Any], value):
                if isinstance(block_raw, dict):
                    block = cast(Dict[str, Any], block_raw)
                else:
                    block = None
                if block is not None and block.get("type") in ("text", "input_text"):
                    text = block.get("text")
                    if isinstance(text, str):
                        clipped = _compaction.middle_omit_trim(text, cap)
                        if clipped != text:
                            out.append({**block, "text": clipped})
                            changed = True
                            continue
                out.append(block_raw)
            return out if changed else cast(List[Any], value), changed
        # OpenAI tool content should be text. Legacy structured values are converted to
        # bounded JSON only in this emergency path, rather than leaking an unbounded blob.
        if value is not None:
            try:
                raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            except (TypeError, ValueError):
                raw = str(value)
            return _compaction.middle_omit_trim(raw, cap), True
        return value, False

    out: List[Dict[str, Any]] = []
    trimmed_fields = 0
    for raw in messages:
        msg = dict(raw)
        # System instructions are fixed overhead rather than history. Do not silently
        # corrupt them; caller rejects if those alone still exhaust the safe budget.
        if msg.get("role") != "system":
            content, changed = _trim_content(msg.get("content"))
            if changed:
                msg["content"] = content
                trimmed_fields += 1
        if msg.get("role") == "assistant":
            for key in ("reasoning_content", "thinking", "reasoning"):
                value = msg.get(key)
                if isinstance(value, str):
                    clipped = _compaction.middle_omit_trim(value, cap)
                    if clipped != value:
                        msg[key] = clipped
                        trimmed_fields += 1
                    break
        out.append(msg)
    return out, trimmed_fields


def estimate_image_tokens(image_count: int) -> int:
    """当前投影口径下 ``image_count`` 张图片的 token 估值。"""
    return _projection_config().image_weight(max(0, int(image_count)), "token")


# 判定阈值：token 口径。**纯百分比驱动**——触发线 = 模型窗口 × max_window_fraction()，
# 压缩目标 = 模型窗口 × min_window_fraction()，二者天然形成滞后区间（默认 33%→66%）防抖。
# 绝对值 *_MAX_TOKENS / *_HARD_MAX_TOKENS 退居兜底：仅在拿不到 model_id 或窗口过小
# （< small_window_floor()）时用，避免小窗口下可行带塌缩死锁。
# verbatim_bounds() / verbatim_hard_max_chars() / verbatim_min_tail_chars() 仍是字符口径，
# 供展示端点与 transcript 估长用；判定一律走下面的 *_tok。
def max_window_fraction() -> float:
    """触发压缩的模型窗口占比；默认 0.66。越界（非 (0,1]）回退默认。"""
    f = _cfg_num("FLOPS_CONTEXT_MAX_WINDOW_FRACTION", 0.66)
    if not (0.0 < f <= 1.0):
        return 0.66
    return f


def min_window_fraction() -> float:
    """压缩后目标的模型窗口占比；默认 0.33。越界回退默认；并强制 < max_window_fraction()。"""
    f = _cfg_num("FLOPS_CONTEXT_MIN_WINDOW_FRACTION", 0.33)
    if not (0.0 < f <= 1.0):
        f = 0.33
    mx = max_window_fraction()
    if f >= mx:
        # 目标必须严格低于触发线，否则滞后区间塌缩 → 抖动/死循环。clamp 到触发线一半。
        f = mx * 0.5
    return f


def small_window_floor() -> int:
    """模型窗口低于此值（token）时百分比方案才退回绝对兜底。

    从 100K 降到 20K：旧 100K 地板会把『已知的中小窗口』（如 qwen-max 真实 30,720）误判为
    不可用 → 换成更大的绝对兜底 soft 64K / hard 80K，反而**超过真实窗口 → 必超限**。
    降到 20K 后，[20K, 100K) 的已知窗口改走百分比方案（窗口×0.66 触发 / ×0.95 硬闸），
    始终落在真实窗口内。仅当窗口 < 20K（极小或不可查）才用绝对兜底——此时百分比带会与
    绝对 min-tail(20K) 塌缩，绝对兜底确实更稳。"""
    return max(1, _cfg_int("FLOPS_CONTEXT_SMALL_WINDOW_FLOOR_TOKENS", 20_000))


def _model_window_usable(model_id: Optional[str]) -> int:
    """可用于百分比方案的模型窗口；0 表示不可用（无 model_id 或窗口 < floor）→ 走绝对兜底。
    已知的中小窗口（≥ floor，如 qwen-max 30K）直接返回真窗走百分比，不再丢弃换更大的绝对兜底。"""
    if not model_id:
        return 0
    window = model_max_input_tokens_for(model_id)
    if window < small_window_floor():
        return 0
    return window


def verbatim_max_tokens_limit(model_id: Optional[str] = None) -> int:
    """软触发线（token）：合计超过即（异步）压缩。
    有 model_id 且窗口 ≥ small_window_floor() → 模型窗口 × max_window_fraction()；
    否则回退绝对值（窗口不可查 / 太小时兜底，原 200K 字符 ÷ blended ratio ≈ 64K）。"""
    window = _model_window_usable(model_id)
    if window > 0:
        return max(1, int(window * max_window_fraction()))
    return max(1, _cfg_int("FLOPS_CONTEXT_COMPRESS_VERBATIM_MAX_TOKENS", 64_000))


def verbatim_min_tokens() -> int:
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TOKENS", 0))


def verbatim_hard_max_tokens(model_id: Optional[str] = None) -> int:
    """硬上限（token）：合计超过须排空压缩后再调主模型。由软触发线派生（不暴露第三个旋钮）：
    百分比方案下 = max(soft+1, 窗口×0.95)；绝对兜底下 = max(soft+1, 配置绝对值)。"""
    soft = verbatim_max_tokens_limit(model_id)
    window = _model_window_usable(model_id)
    if window > 0:
        return max(soft + 1, int(window * 0.95))
    v = _cfg_int("FLOPS_CONTEXT_COMPRESS_VERBATIM_HARD_MAX_TOKENS", 80_000)  # 250K字符÷3.1
    return max(soft + 1, v)


#: min-tail 相对模型窗口的上限占比。小窗口下把绝对 min-tail 压到窗口内，防可行带塌缩（见下）。
_MIN_TAIL_WINDOW_FRACTION = 0.25


def verbatim_min_tail_tokens(model_id: Optional[str] = None) -> int:
    """逐字尾部下限（token）。绝对配置值 20K，但**受模型窗口封顶**（窗口 × 0.25）。

    为什么要封顶：min-tail 是绝对值地板，而触发线/目标是窗口百分比。窗口一小，两者就打架——
    以本地 flops 模型 20,480 为例，未封顶时 min_tail(20,000) 已经超过软触发线(13,516)，
    切分点判定 `_tail_verbatim_constraints_met` 永远要求「尾部 ≥ 20K token」，等价于**只能全量
    verbatim**：压不动 → 一路涨到硬闸 19,456 → 每次都排空同步压缩、每次又切不出合法点 = 卡死。
    同样的账在 dashscope/qwen-max（30,720）上也成立（floor_hi 30,000 > trigger 20,275）。
    封顶后 20,480 → min_tail 5,120，与 target_hi 9,120 / trigger 13,516 / hard 19,456 层层递增。
    大窗口（≥80K）下 窗口×0.25 ≥ 20K，取配置值本身，**行为不变**。"""
    base = max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_TOKENS", 20_000))
    window = _model_window_usable(model_id)
    if window <= 0:
        return base
    return max(0, min(base, int(window * _MIN_TAIL_WINDOW_FRACTION)))


def verbatim_bounds_tok(model_id: Optional[str] = None) -> Tuple[int, int]:
    """repair / rehome 判定『active 是否还在可接受区间』用：(下限, 上限)。
    上限 = 软触发线（百分比或绝对，与 plan 的 trigger 同源），从而落在 [下限, 触发线] 区间内的
    active 不被重做——这正是 33%→66% 滞后的实现（不在此处用 min_frac 收窄，否则会反复 rehome）。"""
    mn = verbatim_min_tokens()
    mx = verbatim_max_tokens_limit(model_id)
    if mx <= mn:
        mx = mn + 1
    return mn, mx


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _prune_context_summaries_above_exclusive_end(conversation: Dict[str, Any], cap_exclusive_end: int) -> bool:
    """删除 covers_exclusive_end > cap 的归档（覆盖范围更激进的旧摘要）。返回是否改动了列表。"""
    summaries_raw = conversation.get("context_summaries")
    if not isinstance(summaries_raw, list):
        return False
    summaries = cast(List[Any], summaries_raw)
    kept: List[Dict[str, Any]] = []
    for s in summaries:
        if not isinstance(s, dict):
            continue
        s = cast(Dict[str, Any], s)
        ex = s.get("covers_exclusive_end")
        if isinstance(ex, int) and ex > cap_exclusive_end:
            continue
        kept.append(s)
    if len(kept) == len(summaries):
        return False
    n_drop = len(summaries) - len(kept)
    conversation["context_summaries"] = kept
    logger.info(
        "context_compress: pruned %s archive record(s) with covers_exclusive_end > %s",
        n_drop,
        cap_exclusive_end,
    )
    return True


def serialize_messages_for_summary(
    messages: List[Dict[str, Any]],
    start: int,
    end: int,
) -> str:
    """闭区间逻辑：[start, end) 与 Python slice 一致。tool 行使用与主模型相同的软裁剪。"""
    return _compaction.serialize_messages_for_summary(_projection_config(), messages, start, end)


def _build_from_scratch_transcript(messages: Sequence[Dict[str, Any]], new_until: int) -> str:
    """
    构造从 messages[0:new_until) 的完整 transcript，作为 _FROM_SCRATCH_PROMPT 的输入。
    若超过 max_transcript_chars_for_summary()，从最早一端做硬截断（保留最近端 + 前置截断
    标记），换取 cs[N] 不再依赖 cs[N-1]（断代际衰减）。
    """
    # 正常聊天只解密摘要之后的尾部；重新摘要必须读到覆盖区的真实原文，
    # 不能把密文形态下的 content=None 当成空历史。
    source = [_prepare_context_message(dict(m)) for m in messages[:new_until]]
    return _compaction.build_from_scratch_transcript(
        _projection_config(), source, len(source), _default_format_metadata,
        max_transcript_chars=max_transcript_chars_for_summary(),
    )


def _get_active_summary(conversation: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    aid = conversation.get("active_context_summary_id")
    if not aid or not isinstance(aid, str):
        return None
    summaries_raw: Any = conversation.get("context_summaries") or []
    summaries: List[Any] = cast(List[Any], summaries_raw) if isinstance(summaries_raw, list) else []
    for s in summaries:
        if not isinstance(s, dict):
            continue
        s = cast(Dict[str, Any], s)
        if s.get("id") == aid:
            return s
    return None


def _record_from_dict(d: Dict[str, Any]) -> _CompactionRecord:
    return _CompactionRecord(
        id=str(d.get("id") or ""),
        covers_exclusive_end=int(d.get("covers_exclusive_end") or 0),
        summary_text=str(d.get("summary_text") or ""),
        created_at=d.get("created_at"),
        supersedes=d.get("supersedes"),
    )


def _archive_records(conversation: Dict[str, Any]) -> List[_CompactionRecord]:
    summaries_raw = conversation.get("context_summaries")
    if not isinstance(summaries_raw, list):
        return []
    summaries = cast(List[Any], summaries_raw)
    out: List[_CompactionRecord] = []
    for s in summaries:
        if not isinstance(s, dict):
            continue
        s = cast(Dict[str, Any], s)
        if s.get("id"):
            out.append(_record_from_dict(s))
    return out


def repair_stale_context_summary(
    conversation: Dict[str, Any],
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    *,
    model_id: Optional[str] = None,
) -> bool:
    """
    只修正缺失摘要或越界的覆盖范围。尾部变短由投影回补，变长由压缩规划处理，
    不因为 token 数量改变就清空一个仍然有效的摘要。

    「active 丢失（id 为空或指向已被 prune 的记录）」时若归档里没有合规摘要可以立即免 LLM
    重选，会清掉悬空的 active_context_summary_id 指针——否则一旦 active 丢了就只能干等下一次
    worker 重新摘要，期间整段退化为全量 verbatim（历史上是一次真实卡死事故的直接原因）。
    """
    if context_policy.ENABLED and conversation.get(STATE_KEY):
        return False
    summaries = conversation.get("context_summaries")
    if not isinstance(summaries, list):
        conversation["context_summaries"] = []
    msgs_raw: Any = conversation.get("messages") or []
    msgs: Sequence[Dict[str, Any]] = (
        cast(Sequence[Dict[str, Any]], msgs_raw)
        if isinstance(msgs_raw, Sequence) and not isinstance(msgs_raw, (str, bytes))
        else []
    )
    active = _get_active_summary(conversation)
    active_id_raw = conversation.get("active_context_summary_id")
    active_id = active_id_raw if isinstance(active_id_raw, str) else None

    outcome = _compaction.repair_active(
        _compaction_policy(), _projection_config(), msgs,
        _record_from_dict(active) if active else None,
        _archive_records(conversation),
        _default_format_metadata,
        active_id=active_id,
        primary_system_l1_chars=primary_system_l1_chars, tools_schema_l1_chars=tools_schema_l1_chars,
        window_usable=_window_usable(model_id),
    )
    if not outcome.changed:
        return False

    conversation["active_context_summary_id"] = outcome.new_active_id
    if outcome.prune_above_exclusive_end is not None:
        _prune_context_summaries_above_exclusive_end(conversation, outcome.prune_above_exclusive_end)
    if outcome.new_active_id is None:
        logger.info("context_compress: repair cleared active summary (no rehome candidate)")
    else:
        logger.info("context_compress: repair rehomed active to %s", outcome.new_active_id)
    return True


_EXPLICIT_INCOMPLETE_FINISH_REASONS = frozenset({
    "length",
    "max_tokens",
    "content_filter",
    "tool_calls",
    "incomplete",
    "failed",
    "cancelled",
    "canceled",
    "error",
})


def _explicit_incomplete_finish_reason(finish_reason: object) -> Optional[str]:
    """Return a fixed reason only when the provider explicitly reported truncation/failure.

    Missing (``None`` / ``""``) and normal provider terminal values (``"stop"``,
    ``"end_turn"``, ``"completed"``, etc.) return ``None`` and are not hard-rejected.
    """
    if not isinstance(finish_reason, str):
        return None
    normalized = finish_reason.strip().lower()
    if normalized in _EXPLICIT_INCOMPLETE_FINISH_REASONS:
        if normalized == "max_tokens":
            return "length"
        if normalized == "canceled":
            return "cancelled"
        return normalized
    return None


class IncompleteContextSummary(RuntimeError):
    """The provider returned a rejected partial summary."""

    def __init__(self, candidate: str, finish_reason: object = None) -> None:
        safe_reason = _explicit_incomplete_finish_reason(finish_reason) or "unknown"
        super().__init__(f"Context summary incomplete: {safe_reason}")
        self.candidate = candidate


def _call_summary_llm(
    user_prompt: str,
    main_model_id: str,
) -> str:
    """
    压缩调用走 **主模型**（与用户日常对话同模型），不再用 auxiliary "title" 小快模型。
    小模型在长中文 transcript → 摘要这一对里历史上会犯三件事：（1）整段切到英文 bullet；
    （2）尾部跳针重复；（3）4096 max_tokens 强行截断把信息抹光。主模型 + 16384 max_tokens
    一次性挡住前两件，第三件配合更大输出窗口。
    """
    mid = (main_model_id or "").strip()
    if not mid:
        # 极少数路径上层没传 main_model_id 时回退到 title 辅助；同时记 warning。
        bundle = auxiliary_task_litellm_bundle("", "title")
        logger.warning(
            "context_compress: no main_model_id supplied; falling back to auxiliary 'title' model "
            "(quality will degrade — caller should pass conversation's main_model_id)"
        )
        mid = bundle.logical_model_id
    litellm_model, kwargs = get_litellm_model_and_kwargs(mid)
    kwargs = dict(kwargs)
    if not str(kwargs.get("api_key") or "").strip():
        raise RuntimeError(f"No API key for compress main model {mid!r}")

    # 压缩在主对话 proxy context 之前跑：按模型 scoped 设/还原 proxy env
    with llm_proxy_env_for_model(mid):
        completion_kwargs: Dict[str, Any] = dict(
            model=litellm_model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You compress conversation transcripts into faithful, language-preserving "
                        "structured notes. Output only the requested sections. NEVER switch the output "
                        "language away from the transcript's primary language (in particular, do not "
                        "translate Chinese conversations into English summaries)."
                    ),
                },
                {"role": "user", "content": user_prompt},
            ],
            **temperature_kwargs(litellm_model, 0.2),
            max_tokens=max_output_tokens(),
            **kwargs,
        )
        # 与主对话 seam 共用后端选择；同步压缩运行于 worker 线程。
        # Responses 上游使用流式传输，但摘要必须等到正文聚合完成后再交给质量门。
        backend = responses_backend.backend_for_completion_kwargs(completion_kwargs)
        completion_kwargs.pop(responses_backend.FLOPS_BACKEND_KWARG, None)
        if backend is not None:
            body, token = responses_backend.chat_body_from_completion_kwargs(completion_kwargs, backend)
            result = asyncio.run(responses_backend.collect_chat_completion(body, token, backend))
            choice_result = result["choices"][0]
            candidate = str(choice_result["message"].get("content") or "").strip()
            finish_reason = choice_result.get("finish_reason")
            if _explicit_incomplete_finish_reason(finish_reason) is not None:
                raise IncompleteContextSummary(candidate, finish_reason)
            return candidate
        from agent.llm_system.request_capture import note_unsupported
        note_unsupported()
        resp = cast(
            "ModelResponse",
            litellm.completion(**completion_kwargs),  # pyright: ignore[reportUnknownMemberType]
        )
    # 未传 stream=True，choices[0] 运行时恒为 Choices（非 StreamingChoices）；
    # ModelResponse.choices 的类型标注是 List[Union[Choices, StreamingChoices]]
    choice_obj = cast("Choices", resp.choices[0])
    choice = choice_obj.message
    text = getattr(choice, "content", None) or ""
    if isinstance(text, list):
        text = cast(List[Any], text)
        parts: List[str] = []
        for b in text:
            if isinstance(b, dict):
                b = cast(Dict[str, Any], b)
                parts.append(b.get("text", ""))
            else:
                parts.append(str(b))
        text = "".join(parts)
    candidate = (text or "").strip()
    finish_reason = getattr(choice_obj, "finish_reason", None)
    if _explicit_incomplete_finish_reason(finish_reason) is not None:
        raise IncompleteContextSummary(candidate, finish_reason)
    return candidate


def _fixed_overhead_components(
    primary_chars: int, tools_chars: int, primary_tokens: Optional[int], tools_tokens: Optional[int],
) -> Dict[str, Union[str, int]]:
    return {
        "system_tokens": max(0, primary_tokens if primary_tokens is not None else _approx_tokens_from_chars(primary_chars)),
        "tools_schema_tokens": max(0, tools_tokens if tools_tokens is not None else _approx_tokens_from_chars(tools_chars)),
        "system_token_source": "provided" if primary_tokens is not None else "char_estimate",
        "tools_token_source": "provided" if tools_tokens is not None else "char_estimate",
    }


def _log_compaction_refusal(
    redis_key: str, request_id: str, model: str, stage: str, code: str, **details: Any,
) -> None:
    from agent.llm_system.request_capture import compaction_origin
    logger.warning("context_compaction_result %s", json.dumps({
        "request_id": request_id, "model": model, "stage": stage, "code": code,
        **compaction_origin(redis_key), **details,
    }, separators=(",", ":")))


def _plan_new_compaction(
    conversation: Dict[str, Any],
    primary_system_l1_chars: int,
    tools_schema_l1_chars: int,
    *,
    model_id: Optional[str] = None,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
    force: bool = False,
    preflight: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    只读：判断是否需要触发新的压缩 + 计算切分点。返回 None 表示不需要；否则返回:
        {"prev_end": int, "prev_text": str, "new_until": int}

    **纯百分比驱动**（model_id 给得到模型窗口时）：
      trigger   = 窗口 × max_window_fraction()  —— 触发线（合计超过才压）
      target_hi = 窗口 × min_window_fraction()  —— 切分目标天花板（_compute_ideal 的 max_c）
      target_lo = target_hi - slack             —— 切分目标地板（_compute_ideal 的 min_c）
    天然形成 min_frac→max_frac 滞后区间：压到 ~target_hi 后要重新涨到 trigger 才会再压。
    拿不到窗口时退回绝对兜底（见 _compaction_plan_thresholds），行为与上线前一致。

    代际策略把 `prev_text` 与新增覆盖历史一起摘要，输入超限明确失败；下面保留的旧路径
    仅用于未采用代际状态的兼容调用，其摘要仍从历史起点重新构造。

    `prev_end` 仍然导出，供同步入口校验"新 new_until 必须严格大于上一代覆盖范围"。
    """
    if context_policy.ENABLED and conversation.get(STATE_KEY):
        primary = primary_system_l1_tokens if primary_system_l1_tokens is not None else _approx_tokens_from_chars(primary_system_l1_chars)
        tools = tools_schema_l1_tokens if tools_schema_l1_tokens is not None else _approx_tokens_from_chars(tools_schema_l1_chars)
        return context_policy.plan(conversation, model_id=model_id,
            fixed_overhead_tokens=max(0, primary) + max(0, tools), force=force, preflight=preflight)
    msgs_raw = conversation.get("messages")
    msgs: Sequence[Dict[str, Any]] = (
        cast(Sequence[Dict[str, Any]], msgs_raw)
        if isinstance(msgs_raw, Sequence) and not isinstance(msgs_raw, (str, bytes))
        else []
    )
    active = _get_active_summary(conversation)
    plan = _compaction.plan_new_compaction(
        _compaction_policy(), _projection_config(), msgs,
        _record_from_dict(active) if active else None,
        _default_format_metadata,
        primary_system_l1_chars=primary_system_l1_chars, tools_schema_l1_chars=tools_schema_l1_chars,
        primary_system_l1_tokens=primary_system_l1_tokens,
        tools_schema_l1_tokens=tools_schema_l1_tokens,
        window_usable=_window_usable(model_id),
        force=force,
    )
    if plan is None:
        return None
    return {"prev_end": plan.prev_end, "prev_text": plan.prev_text, "new_until": plan.new_until}


# ---------------------------------------------------------------------------
# 异步压缩调度（fire-and-forget）：
# - 同一会话同时只允许一个压缩任务进行中；新调度发现仍在跑则直接跳过。
# - 后台任务：重新 load Redis 拿最新 conversation -> repair -> plan -> 调辅助 LLM ->
#   通过 append_compaction_record_and_set_active 增量写回，**不**写 message:* 子键，
#   避免与并发主请求互相覆盖造成消息丢失。
# - 当前实现仅做进程内去重；多 worker 部署需在 _try_acquire_inflight 前再加 Redis 锁。
# ---------------------------------------------------------------------------

_inflight_lock = threading.Lock()
_inflight_tasks: Dict[str, "asyncio.Task[Any]"] = {}
_manual_inflight_tasks: Set["asyncio.Task[Any]"] = set()


# Track only automatic workers that passed planning. Threads can outlive their
# awaiting run on cancellation, so each worker releases its own activity.
_automatic_activity: Dict[str, int] = {}


def set_automatic_compaction_activity(redis_key: str, running: bool) -> None:
    with _inflight_lock:
        count = _automatic_activity.get(redis_key, 0) + (1 if running else -1)
        if count > 0:
            _automatic_activity[redis_key] = count
        else:
            _automatic_activity.pop(redis_key, None)


def automatic_compaction_running(redis_key: str) -> bool:
    with _inflight_lock:
        return redis_key in _automatic_activity


def _inflight_key(user_id: str, conversation_id: str) -> str:
    return f"{user_id}:{conversation_id}"


def is_compaction_running(user_id: str, conversation_id: str) -> bool:
    """供观测/测试使用：当前会话是否有进行中的压缩任务。"""
    with _inflight_lock:
        t = _inflight_tasks.get(_inflight_key(user_id, conversation_id))
        return bool(t and not t.done())


def manual_compaction_status(user_id: str, conversation_id: str,
                             request_id: str = "") -> Dict[str, Any]:
    """Return content-free server-authoritative state for manual compaction UI.

    The in-process task is authoritative for the live state.  Durable
    diagnostics supply the terminal result after a browser remount.  A durable
    ``running`` row without a live task is reported as unknown rather than
    pretending that an interrupted worker completed.
    """
    requested = compaction_diagnostics.get_request_task(conversation_id, request_id) if request_id else None
    with _inflight_lock:
        task = _inflight_tasks.get(_inflight_key(user_id, conversation_id))
        live_kind = ("manual" if task in _manual_inflight_tasks else "automatic") if task and not task.done() else None
    if live_kind and (not request_id or requested is not None):
        return {
            "ok": True,
            "compacted": False,
            "status": "running",
            "code": "compaction_in_progress",
            "message": "正在压缩当前对话上下文…",
            "conversation_id": conversation_id,
            **({"trigger_kind": "automatic"} if live_kind == "automatic" else {}),
        }

    latest = requested if request_id else compaction_diagnostics.latest_manual_task(conversation_id)
    if latest is None:
        return {
            "ok": True,
            "compacted": False,
            "status": "idle",
            "code": "no_manual_compaction",
            "message": "",
            "conversation_id": conversation_id,
        }

    started_at = latest.get("started_at")
    finished_at = latest.get("finished_at")
    if latest.get("outcome") == "running":
        return {
            "ok": False,
            "compacted": False,
            "status": "unknown",
            "code": "compaction_status_unknown",
            "message": "暂时无法确认压缩是否仍在进行，请稍后刷新。",
            "conversation_id": conversation_id,
            "started_at": started_at,
            "finished_at": finished_at,
        }

    translated: Dict[str, Any]
    if latest.get("outcome") == "success":
        translated = translate_compaction_outcome("ok:diagnostic")
    else:
        failure_reason = str(latest.get("failure_reason") or "context_generation_error")
        if failure_reason == "disabled":
            translated = translate_compaction_outcome("disabled")
        elif failure_reason == "compaction_in_progress":
            # This row is terminal: the live-task check above has already
            # proved the competing task is no longer running.  Do not return
            # the live 409 code or clients would poll forever.
            translated = {
                "ok": False,
                "compacted": False,
                "status": "failed",
                "code": "compaction_conflict_finished",
                "message": "本次请求未启动；另一项压缩已结束，请刷新对话查看结果。",
            }
        else:
            translated = translate_compaction_outcome(f"skip:{failure_reason}")
    translated.pop("http_status", None)
    translated.update(
        conversation_id=conversation_id,
        started_at=started_at,
        finished_at=finished_at,
    )
    if translated.get("compacted") is True:
        try:
            state, active = _context_policy_store.load(user_id, conversation_id)
            translated["current_generation"] = state.get("generation") if isinstance(state, dict) else None
            translated["current_active_context_summary_id"] = active.id if active else None
        except Exception:
            # The diagnostic terminal result remains authoritative; a display
            # snapshot read failure must not turn it back into a running task.
            translated["current_generation"] = None
            translated["current_active_context_summary_id"] = None
    return translated


def borrow_inflight_compaction_task(
    user_id: str, conversation_id: str
) -> Optional["asyncio.Task[Any]"]:
    """取出当前会话进行中的压缩 Task（可能已完成）；用于硬上限处 await。须在锁外 await。"""
    with _inflight_lock:
        return _inflight_tasks.get(_inflight_key(user_id, conversation_id))


async def await_context_compaction_if_past_hard_limit(
    *,
    user_id: str,
    conversation_id: str,
    redis_client: Any,
    redis_key: str,
    meta: Dict[str, Any],
    main_model_id: str,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
    request_id: str = "",
    max_drain_rounds: int = 12,
    budget_tokens: Optional[int] = None,
    before_drain: Optional[Callable[[], Awaitable[None]]] = None,
) -> bool:
    """
    L1 合计 > 安全预算时：先 await 已在跑的压缩任务；若无则同步跑一轮 worker；
    再从 Redis 刷新摘要字段到内存（不覆盖 messages），必要时 repair。
    循环直到合计 ≤ 安全预算或无法继续规划压缩。返回 ``True`` 仅表示当前估算
    已在预算内；``False`` 表示无法继续压缩，调用方仍须核验最终请求。
    """
    if not context_compress_enabled():
        return True
    hard = budget_tokens if budget_tokens is not None else context_wire_safe_tokens(main_model_id)
    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))
    fmt = _default_format_metadata

    def _combined() -> int:
        return combined_projection_decision_tokens(
            meta,
            prim,
            tools,
            primary_system_l1_tokens=primary_system_l1_tokens,
            tools_schema_l1_tokens=tools_schema_l1_tokens,
            format_metadata=fmt,
            model_id=main_model_id,
        )

    # to_thread：逐条对尾部做 tier 分档 + 字符/token 加权，纯 CPU，量级跟真实投影构建
    # 同一档（实测千条级消息 ~50-60ms）——跟同函数下面的 repair_stale_context_summary /
    # _run_compaction_worker_sync 一样不该裸跑在事件循环上。
    combined_v = await asyncio.to_thread(_combined)
    if combined_v <= hard:
        return True

    if before_drain is not None:
        # worker 从持久化历史重新读取；先提交本步已完成的工具和新入站消息，
        # 摘要完成后只刷新摘要字段，不用数据库快照覆盖内存消息。
        await before_drain()

    logger.info(
        "[%s] context_compress: combined_tok=%s > hard_max_tok=%s, draining before LLM",
        request_id,
        combined_v,
        hard,
    )

    rounds = max(1, int(max_drain_rounds))
    for i in range(rounds):
        if i > 0:
            combined_v = await asyncio.to_thread(_combined)
        if combined_v <= hard:
            return True

        t = borrow_inflight_compaction_task(user_id, conversation_id)
        if t is not None and not t.done():
            try:
                await t
            except asyncio.CancelledError:
                logger.info(
                    "[%s] context_compress: inflight compaction cancelled", request_id
                )
        else:
            result = await asyncio.to_thread(
                _run_compaction_worker_sync,
                redis_client=redis_client,
                redis_key=redis_key,
                main_model_id=main_model_id,
                primary_system_l1_chars=prim,
                tools_schema_l1_chars=tools,
                primary_system_l1_tokens=primary_system_l1_tokens,
                tools_schema_l1_tokens=tools_schema_l1_tokens,
                request_id=f"{request_id}:hard-drain-{i}",
            )
            logger.info(
                "[%s] context_compress hard-drain sync worker: %s", request_id, result
            )

        previous_projection_id = cast(Dict[str, Any], meta.get(STATE_KEY) or {}).get("projection_id")
        refresh_compaction_state_from_redis(redis_client, redis_key, meta)
        dirty = repair_stale_context_summary(
            meta, primary_system_l1_chars=prim, tools_schema_l1_chars=tools,
            model_id=main_model_id,
        )
        if dirty:
            try:
                update_root_meta_active_summary_id(
                    redis_client, redis_key, meta.get("active_context_summary_id")
                )
            except Exception as e:
                logger.warning(
                    "[%s] context_compress hard-drain repair save failed: %s",
                    request_id,
                    type(e).__name__,
                )

        combined_v = await asyncio.to_thread(_combined)
        if combined_v <= hard:
            return True
        if previous_projection_id and cast(Dict[str, Any], meta.get(STATE_KEY) or {}).get("projection_id") == previous_projection_id:
            _log_compaction_refusal(redis_key, request_id, main_model_id, "hard_drain", "no_generation_progress",
                                   current_tokens=combined_v, send_safety_tokens=hard, drain_round=i + 1)
            return False

        plan = await asyncio.to_thread(
            _plan_new_compaction,
            meta,
            prim,
            tools,
            model_id=main_model_id,
            primary_system_l1_tokens=primary_system_l1_tokens,
            tools_schema_l1_tokens=tools_schema_l1_tokens,
        )
        if plan is None:
            combined_v = await asyncio.to_thread(_combined)
            _log_compaction_refusal(redis_key, request_id, main_model_id, "hard_drain", "no_further_plan",
                                   current_tokens=combined_v, send_safety_tokens=hard, drain_round=i + 1)
            return False

    combined_v = await asyncio.to_thread(_combined)
    _log_compaction_refusal(redis_key, request_id, main_model_id, "hard_drain", "drain_round_limit",
                           current_tokens=combined_v, send_safety_tokens=hard, max_drain_rounds=rounds)
    return False


async def schedule_async_compaction_if_idle(
    *,
    user_id: str,
    conversation_id: str,
    redis_client: Any,
    redis_key: str,
    main_model_id: str,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    request_id: str = "",
    conversation_hint: Optional[Dict[str, Any]] = None,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
) -> str:
    """
    若未启用、当前不需要压缩或已有进行中的任务，则不派发；否则在 event loop 中起后台 task。

    返回字符串状态：
        "disabled" / "no_event_loop" / "not_needed" / "running" / "scheduled"

    `conversation_hint`：调用方手中的内存版 conversation 仅用于「初步」判定是否需要压缩，
    避免不必要的 task 派发；后台任务内部仍会 **重新 load Redis** 重新计算切分点，所以
    与该 hint 不一致也安全（hint 偏旧不会导致漏压，最多多调度一次但被 plan==None 跳过）。

    `_plan_new_compaction` 走 to_thread：纯 CPU（尾部 tier 分档 + 加权，跟
    `await_context_compaction_if_past_hard_limit` 的 `_combined()` 同款量级），只读
    `conversation_hint`，本协程期间没有并发写者，下线程安全。`asyncio.get_running_loop()`/
    `loop.create_task()` 必须留在事件循环线程上，不能一起下线程。
    """
    if not context_compress_enabled():
        return "disabled"
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return "no_event_loop"

    if isinstance(conversation_hint, dict):
        preflight: Dict[str, Any] = {}
        plan_hint = await asyncio.to_thread(
            _plan_new_compaction,
            conversation_hint, primary_system_l1_chars, tools_schema_l1_chars,
            model_id=main_model_id,
            primary_system_l1_tokens=primary_system_l1_tokens,
            tools_schema_l1_tokens=tools_schema_l1_tokens,
            preflight=preflight,
        )
        if code := preflight.pop("code", None):
            preflight.update(_fixed_overhead_components(
                primary_system_l1_chars, tools_schema_l1_chars, primary_system_l1_tokens, tools_schema_l1_tokens
            ))
            _log_compaction_refusal(redis_key, request_id, main_model_id, "schedule_preflight", code,
                                    budget=preflight, summary_capture_status="no_candidate")
        if plan_hint is None:
            return "not_needed"

    inflight_key = _inflight_key(user_id, conversation_id)
    with _inflight_lock:
        existing = _inflight_tasks.get(inflight_key)
        if existing is not None and not existing.done():
            return "running"
        task = loop.create_task(
            _async_compaction_runner(
                inflight_key=inflight_key,
                redis_client=redis_client,
                redis_key=redis_key,
                main_model_id=main_model_id,
                primary_system_l1_chars=primary_system_l1_chars,
                tools_schema_l1_chars=tools_schema_l1_chars,
                request_id=request_id,
                primary_system_l1_tokens=primary_system_l1_tokens,
                tools_schema_l1_tokens=tools_schema_l1_tokens,
            )
        )
        _inflight_tasks[inflight_key] = task

    def _done(t: "asyncio.Task[Any]") -> None:
        with _inflight_lock:
            cur = _inflight_tasks.get(inflight_key)
            if cur is t:
                _inflight_tasks.pop(inflight_key, None)
        if t.cancelled():
            logger.info(
                "[%s] async context_compress task cancelled (key=%s)",
                request_id,
                inflight_key,
            )
            return
        exc = t.exception()
        if exc is not None:
            logger.warning(
                "[%s] async context_compress task raised: %s",
                request_id,
                type(exc).__name__,
                exc_info=False,
            )

    task.add_done_callback(_done)
    return "scheduled"


async def _async_compaction_runner(
    *,
    inflight_key: str,
    redis_client: Any,
    redis_key: str,
    main_model_id: str,
    primary_system_l1_chars: int,
    tools_schema_l1_chars: int,
    request_id: str,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
) -> None:
    started = datetime.now(timezone.utc)
    try:
        result = await asyncio.to_thread(
            _run_compaction_worker_sync,
            redis_client=redis_client,
            redis_key=redis_key,
            main_model_id=main_model_id,
            primary_system_l1_chars=primary_system_l1_chars,
            tools_schema_l1_chars=tools_schema_l1_chars,
            request_id=request_id,
            primary_system_l1_tokens=primary_system_l1_tokens,
            tools_schema_l1_tokens=tools_schema_l1_tokens,
        )
    except Exception as e:
        logger.warning(
            "[%s] async context_compress worker raised: %s (key=%s)",
            request_id,
            e,
            inflight_key,
            exc_info=False,
        )
        return
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    logger.info(
        "[%s] async context_compress finished: %s (key=%s elapsed=%.2fs)",
        request_id,
        result,
        inflight_key,
        elapsed,
    )


def _record_compaction_entry_refusal(
    *, user_id: str, conversation_id: str, request_id: str, main_model_id: str,
    trigger_reason: str, failure_reason: str, mode: str,
) -> None:
    """Best-effort terminal diagnostic before a compaction can be planned."""
    from agent.llm_system.request_capture import compaction_origin
    task_id = "ct-" + uuid.uuid4().hex
    started_at = datetime.now(timezone.utc).timestamp()
    trigger_kind = "manual" if trigger_reason.startswith("manual_") else "automatic"
    redis_key = f"conversation:{user_id}:{conversation_id}"
    capture_status = "missing_conversation_key" if failure_reason == "missing_conversation_key" else "no_candidate"
    _log_compaction_refusal(redis_key, request_id, main_model_id, "worker_entry", failure_reason,
                           task_id=task_id, mode=mode, trigger_kind=trigger_kind, summary_capture_status=capture_status)
    try:
        compaction_diagnostics.start_task(
            task_id=task_id,
            conversation_id=conversation_id,
            request_id=request_id,
            trigger_kind=trigger_kind,
            trigger_reason=trigger_reason,
            model=main_model_id,
            started_at=started_at,
        )
        compaction_diagnostics.finish_task(
            task_id=task_id,
            conversation_id=conversation_id,
            request_id=request_id,
            trigger_kind=trigger_kind,
            trigger_reason=trigger_reason,
            model=main_model_id,
            started_at=started_at,
            outcome="failure",
            failure_reason=failure_reason,
            diagnostics={"stage": "worker_entry", "code": failure_reason, "mode": mode,
                         "summary_capture_status": capture_status,
                         **compaction_origin(redis_key)},
            initial_overflow=False,
            model_calls=0,
            segmented_calls=0,
            split_events=0,
            max_depth=0,
        )
    except Exception as exc:
        logger.warning(
            "[%s] forced context compaction diagnostic failed (%s); result unchanged",
            request_id,
            type(exc).__name__,
        )


async def run_forced_compaction_exclusive(
    *,
    user_id: str,
    conversation_id: str,
    redis_client: Any,
    redis_key: str,
    main_model_id: str,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
    request_id: str = "",
    trigger_reason: str,
    mode: str = "standard",
) -> str:
    """强制压缩：共享单会话互斥槽位，跳过阈值但保留预算/质量/CAS。"""
    if not context_compress_enabled():
        _record_compaction_entry_refusal(
            user_id=user_id,
            conversation_id=conversation_id,
            request_id=request_id,
            main_model_id=main_model_id,
            trigger_reason=trigger_reason,
            failure_reason="disabled", mode=mode,
        )
        return "disabled"
    loop = asyncio.get_running_loop()
    inflight_key = _inflight_key(user_id, conversation_id)

    async def _forced_runner() -> str:
        return await asyncio.to_thread(
            _run_compaction_worker_sync,
            redis_client=redis_client,
            redis_key=redis_key,
            main_model_id=main_model_id,
            primary_system_l1_chars=primary_system_l1_chars,
            tools_schema_l1_chars=tools_schema_l1_chars,
            request_id=request_id,
            primary_system_l1_tokens=primary_system_l1_tokens,
            tools_schema_l1_tokens=tools_schema_l1_tokens,
            force=True,
            trigger_reason=trigger_reason,
            mode=mode,
        )

    conflict = False
    with _inflight_lock:
        existing = _inflight_tasks.get(inflight_key)
        if existing is not None and not existing.done():
            conflict = True
            task = None
        else:
            task = loop.create_task(_forced_runner())
            _inflight_tasks[inflight_key] = task
            if trigger_reason.startswith("manual_"):
                _manual_inflight_tasks.add(task)

    if conflict or task is None:
        _record_compaction_entry_refusal(
            user_id=user_id,
            conversation_id=conversation_id,
            request_id=request_id,
            main_model_id=main_model_id,
            trigger_reason=trigger_reason,
            failure_reason="compaction_in_progress", mode=mode,
        )
        return "conflict:compaction_in_progress"

    try:
        return await task
    finally:
        with _inflight_lock:
            _manual_inflight_tasks.discard(task)
            cur = _inflight_tasks.get(inflight_key)
            if cur is task:
                _inflight_tasks.pop(inflight_key, None)


async def run_manual_compaction_exclusive(
    *,
    user_id: str,
    conversation_id: str,
    redis_client: Any,
    redis_key: str,
    main_model_id: str,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
    request_id: str = "",
    mode: str = "standard",
) -> str:
    """手动立即压缩兼容入口；行为由通用强制压缩互斥机制提供。"""
    return await run_forced_compaction_exclusive(
        user_id=user_id,
        conversation_id=conversation_id,
        redis_client=redis_client,
        redis_key=redis_key,
        main_model_id=main_model_id,
        primary_system_l1_chars=primary_system_l1_chars,
        tools_schema_l1_chars=tools_schema_l1_chars,
        primary_system_l1_tokens=primary_system_l1_tokens,
        tools_schema_l1_tokens=tools_schema_l1_tokens,
        request_id=request_id,
        trigger_reason="manual_extreme_compaction" if mode == "extreme_latest_run" else "manual_compaction",
        mode=mode,
    )


def translate_compaction_outcome(outcome: str, *, message_count: int = 0) -> Dict[str, Any]:
    """把压缩工作线程的固定结果码翻译为结构化状态与用户可读文案（不含任何对话正文或凭据）。"""
    if outcome.startswith("ok:"):
        return {
            "ok": True,
            "compacted": True,
            "status": "compacted",
            "http_status": 200,
            "code": "ok",
            "message": "已完成上下文压缩。",
        }
    if outcome == "conflict:compaction_in_progress":
        return {
            "ok": False,
            "compacted": False,
            "status": "conflict",
            "http_status": 409,
            "code": "compaction_in_progress",
            "message": "当前对话正在压缩中，请稍候。",
        }
    if outcome == "disabled":
        return {
            "ok": False,
            "compacted": False,
            "status": "noop",
            "http_status": 200,
            "code": "disabled",
            "message": "当前服务端未启用上下文压缩。",
        }

    code = outcome[len("skip:"):] if outcome.startswith("skip:") else outcome
    if code.startswith("quality_gate"):
        code = "quality_gate"

    if code in ("not_needed", "extreme_already_at_boundary"):
        msg = "对话消息过少，暂无可压缩的历史内容。" if message_count < 2 else "当前对话暂无可压缩的早期内容。"
        return {
            "ok": False,
            "compacted": False,
            "status": "noop",
            "http_status": 200,
            "code": code,
            "message": msg,
        }
    if code == "irreducible_tail_floor":
        msg = (
            "对话消息过少，暂无可压缩的历史内容。"
            if message_count < 2
            else "当前对话历史均在保尾范围内，暂无更多可压缩的早期内容。"
        )
        return {
            "ok": False,
            "compacted": False,
            "status": "noop",
            "http_status": 200,
            "code": "irreducible_tail_floor",
            "message": msg,
        }
    if code == "short_transcript":
        return {
            "ok": False,
            "compacted": False,
            "status": "noop",
            "http_status": 200,
            "code": "short_transcript",
            "message": "可压缩的历史内容过短，无需生成摘要。",
        }
    if code == "concurrent_generation":
        return {
            "ok": False,
            "compacted": False,
            "status": "conflict",
            "http_status": 409,
            "code": "concurrent_generation",
            "message": "检测到并发上下文更新，已保留原状态，请刷新后重试。",
        }
    if code == "context_boundary_unverifiable":
        return {
            "ok": False,
            "compacted": False,
            "status": "conflict",
            "http_status": 409,
            "code": code,
            "message": "旧版压缩记录无法确认摘要来源，请重试以从原始历史恢复。",
        }
    if code in ("summary_source_changed", "history_changed_since_context_boundary", "context_recovery_contended"):
        return {
            "ok": False,
            "compacted": False,
            "status": "conflict",
            "http_status": 409,
            "code": code,
            "message": "压缩期间对话历史已发生变化，已保留原状态，请重试。",
        }
    if code == "extreme_run_boundary_changed":
        return {
            "ok": False, "compacted": False, "status": "conflict", "http_status": 409,
            "code": code, "message": "压缩期间最近一次运行已变化，已保留原状态，请刷新后重试。",
        }

    refusal_messages: Dict[str, Tuple[int, str]] = {
        "extreme_run_boundary_unavailable": (
            422, "这个对话没有可靠的最近运行边界，无法安全执行极致压缩。",
        ),
        "extreme_run_boundary_stale": (
            422, "最近运行边界与当前历史不一致，无法安全执行极致压缩。",
        ),
        "extreme_boundary_before_active_summary": (
            422, "现有摘要已覆盖最近运行的一部分；首版不会重建旧历史，已保留原状态。",
        ),
        "extreme_boundary_splits_tool_pair": (
            422, "最近运行边界会拆开工具调用与结果，无法安全执行极致压缩。",
        ),
        "extreme_fixed_and_run_budget_unattainable": (
            422, "系统内容与完整最近运行已超过发送安全线，无法在保留整个最近运行的前提下压缩。",
        ),
        "summary_input_budget_exceeded": (
            422,
            "待压缩历史超出摘要输入上限，无法在不丢失早期约束的前提下生成摘要；已保留原状态。",
        ),
        "summary_context_overflow": (
            422,
            "待压缩内容超出当前模型的上下文窗口上限，无法完成摘要；已保留原状态。",
        ),
        "summary_segment_indivisible": (
            422,
            "单条待压缩消息已超过摘要模型上下文，无法在不切断消息或工具配对的前提下继续；已保留原状态。",
        ),
        "summary_split_depth_exceeded": (
            422,
            "摘要分段递归已达到安全深度上限，未丢弃任何历史；已保留原状态。",
        ),
        "summary_split_call_budget_exceeded": (
            422,
            "摘要分段调用已达到安全次数上限，未丢弃任何历史；已保留原状态。",
        ),
        "empty_summary_segment": (
            422,
            "摘要模型对某个分段返回空内容，无法安全合并完整历史；已保留原状态。",
        ),
        "irreducible_fixed_and_tail_budget": (
            422,
            "系统提示词、工具定义与保尾内容已超过压缩目标上限，无法安全生成新摘要；已保留原状态。",
        ),
        "post_compaction_target_unattainable": (
            422,
            "压缩后仍超出目标预算上限，未采用新摘要；已保留原状态。",
        ),
        "post_compaction_send_safety_exceeded": (
            422,
            "压缩后的请求仍超过发送安全线，未采用新摘要；已保留原状态。",
        ),
        "post_compaction_no_reduction": (
            422,
            "新摘要没有让请求变小，未采用；已保留原状态。",
        ),
        "recent_tail_contains_orphan_tool_result": (
            422,
            "最近消息中有孤立的工具结果，无法同时保留最近消息并满足工具协议。已保留原状态。",
        ),
        "recent_tail_exceeds_send_safety": (
            422,
            "最近保留的消息本身已超过发送安全线，摘要无法解决；已保留原状态。",
        ),
        "post_compaction_tail_floor_unattainable": (
            422,
            "压缩后无法满足最低保尾要求，未采用新摘要；已保留原状态。",
        ),
        "summary_splits_tool_pair": (
            422,
            "压缩切分点与工具调用配对冲突，已保留原状态。",
        ),
        "invalid_context_tail_boundary": (
            422,
            "上下文尾部边界与工具调用配对冲突，已保留原状态。",
        ),
        "summary_incomplete": (
            422,
            "摘要生成因输出上限未完整结束，未采用残缺摘要；已保留原状态。",
        ),
        "empty_summary": (
            422,
            "模型返回的摘要内容过短，未采用；已保留原状态。",
        ),
        "quality_gate": (
            422,
            "生成的摘要未通过质量门校验（长度、语种或重复检测），已保留原状态。",
        ),
        "missing_api_key": (
            422,
            "当前模型的 API 凭据未就绪，无法执行压缩；已保留原状态。",
        ),
        "provider_auth_error": (
            502,
            "模型供应商 API 认证失败，无法执行压缩；已保留原状态。",
        ),
        "provider_rate_limit": (
            502,
            "模型供应商限流或并发达上限，请稍后重试；已保留原状态。",
        ),
        "provider_timeout": (
            502,
            "摘要请求超时，请稍后重试；已保留原状态。",
        ),
        "provider_unavailable": (
            502,
            "模型供应商服务暂不可用，请稍后重试；已保留原状态。",
        ),
        "provider_request_rejected": (
            502,
            "当前模型拒绝了摘要请求（区域或账号权限限制），可切换模型后重试；已保留原状态。",
        ),
    }
    if code in refusal_messages:
        http_status, msg = refusal_messages[code]
        return {
            "ok": False,
            "compacted": False,
            "status": "failed",
            "http_status": http_status,
            "code": code,
            "message": msg,
        }
    return {
        "ok": False,
        "compacted": False,
        "status": "failed",
        "http_status": 502,
        "code": code or "context_generation_error",
        "message": "上下文压缩失败，已保留原状态，请稍后重试。",
    }


def _run_compaction_worker_sync(
    *,
    redis_client: Any,
    redis_key: str,
    main_model_id: str,
    primary_system_l1_chars: int,
    tools_schema_l1_chars: int,
    request_id: str,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
    force: bool = False,
    trigger_reason: str = "context_threshold",
    mode: str = "standard",
) -> str:
    """
    工作线程：
      1. 从 Redis 重新 load 最新合并态（含主请求并发追加的消息）
      2. repair（仅可能改 active_context_summary_id；用单字段写）
      3. plan + LLM 出摘要 + 增量写新归档（不动 messages）
    """
    def refuse_entry(code: str) -> str:
        parsed = parse_conversation_key(redis_key)
        if parsed:
            _record_compaction_entry_refusal(
                user_id=parsed[0], conversation_id=parsed[1], request_id=request_id, main_model_id=main_model_id,
                trigger_reason=trigger_reason, failure_reason=code, mode=mode,
            )
        else:
            _log_compaction_refusal(redis_key, request_id, main_model_id, "worker_entry", code, mode=mode)
        return "disabled" if code == "disabled" else f"skip:{code}"

    if not context_compress_enabled():
        return refuse_entry("disabled")
    parsed_key = parse_conversation_key(redis_key)
    try:
        if (
            context_policy.ENABLED
            and parsed_key is not None
            and load_merged_conversation is _DEFAULT_LOAD_MERGED_CONVERSATION
        ):
            conv = context_policy.load_windowed_conversation_for_compaction(
                redis_client, parsed_key[0], parsed_key[1],
            )
        else:
            conv = load_merged_conversation(redis_client, redis_key)
    except Exception:
        return refuse_entry("conversation_load_error")
    if not conv:
        return refuse_entry("no_conversation")

    # contextvar fence: 加密 conv 在 worker 线程里必须能拿到 K_conv，否则 load_merged
    # 已经把 messages 留成 ciphertext sentinel 形态，喂给 LLM 出来的会是"对没法识别的
    # 文本做总结"——错误摘要静默落库。
    # asyncio.to_thread 用 contextvars.copy_context() 透传上下文是当前 Python（3.9+）
    # 的契约，但没文档保证未来不变；这里显式拒绝压缩，避免静默劣化。
    if conv.get("encrypted"):
        from agent.crypto_system.crypto_context import get_active_kconv
        if get_active_kconv() is None:
            return refuse_entry("missing_conversation_key")

    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))

    if context_policy.ENABLED:
        parsed = parse_conversation_key(redis_key)
        if not parsed:
            return refuse_entry("invalid_conversation_key")
        primary_tokens = primary_system_l1_tokens if primary_system_l1_tokens is not None else _approx_tokens_from_chars(prim)
        tool_tokens = tools_schema_l1_tokens if tools_schema_l1_tokens is not None else _approx_tokens_from_chars(tools)
        return context_policy.compact(conv, user_id=parsed[0], conversation_id=parsed[1],
            redis_key=redis_key, main_model_id=main_model_id, request_id=request_id,
            fixed_overhead_tokens=max(0, primary_tokens) + max(0, tool_tokens),
            overhead_components=_fixed_overhead_components(
                prim, tools, primary_system_l1_tokens, tools_schema_l1_tokens),
            force=force, trigger_reason=trigger_reason, mode=mode)

    repair_dirty = repair_stale_context_summary(
        conv, primary_system_l1_chars=prim, tools_schema_l1_chars=tools,
        model_id=main_model_id,
    )
    if repair_dirty:
        try:
            update_root_meta_active_summary_id(
                redis_client, redis_key, conv.get("active_context_summary_id")
            )
        except Exception as e:
            logger.warning(
                "[%s] async context_compress repair save failed: %s",
                request_id,
                type(e).__name__,
                exc_info=False,
            )

    plan = _plan_new_compaction(
        conv,
        prim,
        tools,
        model_id=main_model_id,
        primary_system_l1_tokens=primary_system_l1_tokens,
        tools_schema_l1_tokens=tools_schema_l1_tokens,
        force=force,
    )
    if plan is None:
        return "skip:not_needed"

    msgs_raw: Any = conv.get("messages") or []
    msgs: Sequence[Dict[str, Any]] = (
        cast(Sequence[Dict[str, Any]], msgs_raw)
        if isinstance(msgs_raw, Sequence) and not isinstance(msgs_raw, (str, bytes))
        else []
    )
    transcript = _build_from_scratch_transcript(msgs, plan["new_until"])
    if len(transcript.strip()) < 200:
        return "skip:short_transcript"

    automatic = not trigger_reason.startswith("manual_")
    if automatic:
        set_automatic_compaction_activity(redis_key, True)
    try:
        try:
            user_prompt = _compaction.format_summary_prompt(transcript, prev_text=plan["prev_text"])
            from agent.llm_system.request_capture import summary_scope
            raw_envelope = conv.get("k_conv_blob")
            key_envelope = raw_envelope if isinstance(raw_envelope, str) else None
            with summary_scope(redis_key=redis_key, request_id=request_id, model=main_model_id, key_envelope=key_envelope):
                summary_text = _call_summary_llm(user_prompt, main_model_id)
        except Exception as e:
            reason_code = context_policy._classify_summary_exception(e, main_model_id)  # pyright: ignore[reportPrivateUsage]
            logger.warning(
                "[%s] async context_compress LLM failed (%s:%s)",
                request_id,
                type(e).__name__,
                reason_code,
                exc_info=False,
            )
            return f"skip:{reason_code}"

        if not summary_text or not summary_text.strip():
            return "skip:empty_summary"

        gate_fail = _quality_gate_check(
            summary_text, transcript, prev_text=plan["prev_text"]
        )
        if gate_fail:
            logger.warning(
                "[%s] context_compress quality gate REJECTED new summary: %s "
                "(transcript_len=%s summary_len=%s prev_len=%s) — keeping current active",
                request_id,
                gate_fail,
                len(transcript),
                len(summary_text),
                len(plan["prev_text"]),
            )
            return f"skip:quality_gate:{gate_fail}"

        new_id = f"cs-{uuid.uuid4().hex[:12]}"
        old_active_id = conv.get("active_context_summary_id")
        record = {
            "id": new_id,
            "created_at": _utc_iso(),
            "summary_text": _compaction.abbreviate_repeated_summary_lines(summary_text),
            "covers_exclusive_end": plan["new_until"],
            "supersedes": old_active_id if isinstance(old_active_id, str) else None,
        }

        try:
            ok = append_compaction_record_and_set_active(
                redis_client,
                redis_key,
                record=record,
                prune_above_exclusive_end=plan["new_until"],
                new_active_id=new_id,
            )
        except Exception as e:
            logger.warning(
                "[%s] async context_compress save failed: %s",
                request_id,
                type(e).__name__,
                exc_info=False,
            )
            return "skip:save_error"

        if not ok:
            return "skip:save_skipped"

        return f"ok:new_id={new_id} covers_exclusive_end={plan['new_until']}"
    finally:
        if automatic:
            set_automatic_compaction_activity(redis_key, False)


def maybe_compress_and_update_conversation(
    conversation: Dict[str, Any],
    *,
    main_model_id: str,
    redis_client: Any,
    redis_key: str,
    request_id: str = "",
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
) -> Tuple[Dict[str, Any], bool]:
    """
    [DEPRECATED-同步入口，保留供旧调用方使用]
    新代码请用 schedule_async_compaction_if_idle，避免在请求路径上阻塞 agent 循环。

    本函数保持原有契约：满足阈值时同步生成新摘要、增量写归档（不再覆盖 messages 子键），
    并把改动同步到内存 conversation。canonical messages 永不删除。
    """
    if not context_compress_enabled():
        return conversation, False

    if context_policy.ENABLED:
        parsed = parse_conversation_key(redis_key)
        if not parsed:
            return conversation, False
        result = context_policy.compact(conversation, user_id=parsed[0], conversation_id=parsed[1],
            redis_key=redis_key, main_model_id=main_model_id, request_id=request_id,
            fixed_overhead_tokens=_approx_tokens_from_chars(primary_system_l1_chars) + _approx_tokens_from_chars(tools_schema_l1_chars))
        return conversation, result.startswith("ok:")

    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))
    repair_stale_context_summary(
        conversation, primary_system_l1_chars=prim, tools_schema_l1_chars=tools,
        model_id=main_model_id,
    )

    plan = _plan_new_compaction(conversation, prim, tools, model_id=main_model_id)
    if plan is None:
        return conversation, False
    msgs_raw: Any = conversation.get("messages") or []
    msgs: Sequence[Dict[str, Any]] = (
        cast(Sequence[Dict[str, Any]], msgs_raw)
        if isinstance(msgs_raw, Sequence) and not isinstance(msgs_raw, (str, bytes))
        else []
    )

    transcript = _build_from_scratch_transcript(msgs, plan["new_until"])
    if len(transcript.strip()) < 200:
        return conversation, False

    try:
        user_prompt = _compaction.format_summary_prompt(transcript, prev_text=plan["prev_text"])
        from agent.llm_system.request_capture import summary_scope
        with summary_scope(redis_key=redis_key, request_id=request_id, model=main_model_id):
            summary_text = _call_summary_llm(user_prompt, main_model_id)
    except Exception as e:
        logger.warning(
            "[%s] context_compress: LLM failed, skip compress: %s",
            request_id,
            type(e).__name__,
            exc_info=False,
        )
        return conversation, False

    if not summary_text or not summary_text.strip():
        logger.warning("[%s] context_compress: empty summary, skip", request_id)
        return conversation, False

    gate_fail = _quality_gate_check(
        summary_text, transcript, prev_text=plan["prev_text"]
    )
    if gate_fail:
        logger.warning(
            "[%s] context_compress quality gate REJECTED new summary: %s "
            "(transcript_len=%s summary_len=%s prev_len=%s)",
            request_id,
            gate_fail,
            len(transcript),
            len(summary_text),
            len(plan["prev_text"]),
        )
        return conversation, False

    summaries_raw = conversation.get("context_summaries")
    summaries: List[Dict[str, Any]] = (
        cast(List[Dict[str, Any]], summaries_raw) if isinstance(summaries_raw, list) else []
    )
    conversation["context_summaries"] = summaries

    new_id = f"cs-{uuid.uuid4().hex[:12]}"
    old_active_id = conversation.get("active_context_summary_id")
    record = {
        "id": new_id,
        "created_at": _utc_iso(),
        "summary_text": _compaction.abbreviate_repeated_summary_lines(summary_text),
        "covers_exclusive_end": plan["new_until"],
        "supersedes": old_active_id if isinstance(old_active_id, str) else None,
    }
    summaries.append(record)
    conversation["active_context_summary_id"] = new_id
    _prune_context_summaries_above_exclusive_end(conversation, plan["new_until"])

    try:
        ok = append_compaction_record_and_set_active(
            redis_client,
            redis_key,
            record=record,
            prune_above_exclusive_end=plan["new_until"],
            new_active_id=new_id,
        )
        if not ok:
            logger.warning(
                "[%s] context_compress: append_compaction_record skipped (no conv key?)",
                request_id,
            )
            return conversation, False
        logger.info(
            "[%s] context_compress: new summary id=%s covers_exclusive_end=%s archived=%s",
            request_id,
            new_id,
            plan["new_until"],
            len(summaries),
        )
    except Exception as e:
        logger.error("[%s] context_compress: redis save failed: %s", request_id, type(e).__name__)
        return conversation, False

    return conversation, True


def _default_format_metadata(meta: Dict[str, Any]) -> str:
    return format_message_metadata(meta)


def expand_canonical_to_llm_messages(
    messages: List[Dict[str, Any]],
    *,
    start_idx: int = 0,
    end_idx: Optional[int] = None,
    format_metadata: Optional[Callable[[Dict[str, Any]], str]] = None,
    tool_tiers: Optional[Dict[int, str]] = None,
    grade: bool = True,
    user_trim_overrides: Optional[Dict[int, int]] = None,
) -> List[Dict[str, Any]]:
    """与 server.py chat_stream 中逐条展开逻辑保持一致（user metadata -> 前置 system）。
    tool 结果按分级（full/std/stub）裁剪；user 文本 / tool_call 参数按读时软裁；最后对整段做
    图片读时策略（只留最近 K 张图）。tool_tiers 未传时惰性自算（与 counter 同口径）。

    grade=False：关闭分级、user/tool_call 软裁与图片策略——用于「expanded」全量导出口径，
    保持其历史「最大保真、不做投影压缩」的契约。"""
    return _projection_config().expand_canonical_to_llm_messages(
        messages, start_idx=start_idx, end_idx=end_idx,
        format_metadata=format_metadata or _default_format_metadata,
        tool_tiers=tool_tiers, grade=grade, user_trim_overrides=user_trim_overrides,
    )


def build_llm_messages_with_context_projection(
    messages: List[Dict[str, Any]],
    conversation: Dict[str, Any],
    *,
    format_metadata: Optional[Callable[[Dict[str, Any]], str]] = None,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    model_id: Optional[str] = None,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
    backfill: bool = True,
) -> List[Dict[str, Any]]:
    """
    根据 active 摘要构造发给 LLM 的 messages：1 条 system（摘要）+ 可选 1 条 system
    （重新注入最近 K 条已压缩区的 tool 结果）+ 尾部逐条展开。无 active 或无效时与全量展开等价。

    先 repair（可能改写 conversation 的 active_context_summary_id / context_summaries，
    需写回持久化——契约与旧实现一致），再用 repair 后的 active 调框架的纯函数构造 wire。

    model_id：传入则 repair 的可接受区间走百分比触发线（与 plan 同源），避免 builder 与 plan
    用不同上限把 active 反复 rehome。
    """
    repair_stale_context_summary(
        conversation,
        primary_system_l1_chars=primary_system_l1_chars,
        tools_schema_l1_chars=tools_schema_l1_chars,
        model_id=model_id,
    )
    return prepare_context_projection(
        {**conversation, "messages": messages},
        primary_system_l1_chars, tools_schema_l1_chars,
        primary_system_l1_tokens=primary_system_l1_tokens,
        tools_schema_l1_tokens=tools_schema_l1_tokens,
        format_metadata=format_metadata, model_id=model_id, backfill=backfill,
    ).messages

"""Conversation-title mini-agent.

A synchronous one-shot LLM call that decides whether a conversation needs
a new title (and proposes one) via a forced function call.  Split out of
tool_defs.py.

Server-local deps are late-bound (injected by server.py at startup):
``get_time_offset``.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, cast

import litellm

if TYPE_CHECKING:
    from litellm import Choices, ModelResponse

from agent.llm_system.auxiliary_model import (
    auxiliary_completion as _auxiliary_completion,
    temperature_kwargs,
    auxiliary_task_litellm_bundle as _auxiliary_task_litellm_bundle,
    get_auxiliary_model_id as _get_auxiliary_model_id,
    uses_custom_backend_for_auxiliary as _uses_custom_backend_for_auxiliary,
)
from agent.llm_system.dashscope_cache import maybe_apply_dashscope_context_cache as _maybe_apply_dashscope_context_cache
from agent.llm_system import auxiliary_observation, request_capture
from agent.usage_system.metering import parse_usage_from_chunk_or_response

from agent.tools.tool_defs import TITLE_AGENT_TOOLS
from agent.conversation_system.message_normalize import _extract_text_from_message_content  # pyright: ignore[reportPrivateUsage]
from agent.tools.sensitive.review import _parse_first_json_object  # pyright: ignore[reportPrivateUsage]

logger = logging.getLogger(__name__)

# ── late-bound server globals (set by server.py startup wiring) ──
get_time_offset: Optional[Callable[[float], str]] = None

__all__ = ["_suggest_conversation_title_sync"]


def build_title_agent_input(final_messages: Sequence[Dict[str, Any]]) -> List[Dict[str, str]]:
    """标题 agent 的输入：只保留 user/assistant 的纯文本。"""
    return [
        {"role": m["role"], "content": _extract_text_from_message_content(m.get("content") or "")}
        for m in final_messages
        if m.get("role") in ("user", "assistant")
    ]


def should_run_title_agent(
    meta: Dict[str, Any],
    final_messages: Sequence[Dict[str, Any]],
    *,
    user_message_count: Optional[int] = None,
) -> bool:
    """是否触发自动起名。

    三种跳过：
      * ``title_user_set`` —— 用户手动改过名，不要覆盖其明确意图
      * fork 出来的对话续聊未满 3 条 user —— 它开局就背着源对话历史 +「源 title（续）」，
        这时立刻改名会撕裂"我刚 fork 完它怎么改名了"的体感
      * 没有可用于起名的消息
    """
    if meta.get("title_user_set"):
        return False
    if not build_title_agent_input(final_messages):
        return False
    fork_meta = meta.get("forked_from")
    if isinstance(fork_meta, dict):
        fork_meta = cast(Dict[str, Any], fork_meta)
        base = int(fork_meta.get("user_msg_count_at_fork") or 0)
        current = (
            int(user_message_count)
            if user_message_count is not None
            else sum(1 for m in final_messages if m.get("role") == "user")
        )
        if current - base < 3:
            return False
    return True


def _suggest_conversation_title_sync(
    current_title: str,
    messages: List[Dict[str, Any]],
    request_id: str,
    request_start_time: float,
    main_model_id: str,
    origin: request_capture.CaptureContext | None = None,
) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
    """
    同步调用：把完整对话历史交给 mini-agent，通过 function call 返回
    (need_update: bool, new_title: str|None, title_usage: dict|None)；title_usage 为本次调用的 token 用量（若供应商返回）。
    使用最后若干条消息、单条内容截断，控制 token。模型按主模型供应商状态选用（openrouter/minimax 等）。
    """
    auxiliary_model = _get_auxiliary_model_id(main_model_id, "title")
    max_messages = 12
    max_content_chars = 600
    lines: List[str] = []
    for msg in messages[-max_messages:]:
        role = msg.get("role") or "unknown"
        content = _extract_text_from_message_content(msg.get("content") or "")
        if len(content) > max_content_chars:
            content = content[: max_content_chars] + "…"
        if role == "user":
            lines.append(f"【用户】{content}")
        elif role == "assistant":
            lines.append(f"【助手】{content}")
        else:
            lines.append(f"【{role}】{content}")
    dialog_text = "\n\n".join(lines) if lines else "（无内容）"
    system_prompt = (
        "你是对话标题助手。看完最近的对话内容，决定是否需要更新对话标题。\n"
        "标题用于边栏列表，用户靠它在一堆对话里一眼认出这条 —— 所以标题必须**具体到主题**，"
        "不能是\"对话/讨论/问题\"这类没有信息量的元词。\n"
        "\n"
        "# 标题写作规则\n"
        "- 长度 ≤20 字（中英混排按视觉宽度算）；过长会被截断。\n"
        "- 名词短语为主，落在\"做了什么 / 讨论了什么 / 在解决什么\"。\n"
        "- 主题词直接开头，不要套\"关于…\"/\"如何…\"/\"我想…\"这类前缀。\n"
        "- 结尾不带句号、问号、感叹号。\n"
        "- 禁用元词：对话、聊天、讨论、请教、帮助、咨询、我的、用户、问题。\n"
        "\n"
        "# 何时返回 need_update=true\n"
        "默认倾向**保守**：当前标题只要还能让人在列表里认出这条对话，就 need_update=false。\n"
        "仅当以下任一成立才更新：\n"
        "1. 当前标题为空、是\"新对话\"或其它占位文本。\n"
        "2. 对话主题相比当前标题已明显跑题（最近内容讨论的几乎都是别的事）。\n"
        "3. 当前标题包含元词、与内容明显错位、或异常冗长。\n"
        "寒暄、问候、还没形成明确主题时一律 need_update=false。\n"
        "\n"
        "# 正例\n"
        "- FlowDoc 表格拖拽穿透\n"
        "- Redis slowlog 排查与扩容\n"
        "- iOS 推送 token 注册流程\n"
        "- 审阅 SRP-6a rollout 计划\n"
        "- 自动起标题提示词优化\n"
        "\n"
        "# 反例（不要这样写）\n"
        "- 用户的问题             ← 元词、不具体\n"
        "- 关于编程的讨论          ← 元词、抽象\n"
        "- 调试 bug              ← 看不出哪个 bug\n"
        "- 如何在 Flops 后端实现按用户分库的 Redis 路由策略  ← 太长、套\"如何\"前缀\n"
        "- 登录修好啦！           ← 带情绪标点\n"
        "- 新对话                ← 占位文本，必须替换\n"
        "\n"
        "必须通过 suggest_conversation_title 工具输出你的判断；need_update=true 时必须提供 new_title。"
    )
    user_prompt = f"当前标题：{current_title or '（无）'}\n\n对话内容：\n{dialog_text}"
    try:
        # 重新挂回主模型 owner（auxiliary_model 只是 bare market id）：否则 BYOK 用户（zhipu-coding /
        # compshare-coding 这类纯订阅套餐，后台本不配 key）解析出空 api_key，litellm 报 Missing
        # credentials，标题 agent 静默失败（与 smart_summary 同因，见该模块同款修复）。
        _bundle = _auxiliary_task_litellm_bundle(main_model_id, "title")
        _lm_model = _bundle.litellm_model
        _lm_kw: Dict[str, Any] = {"api_key": _bundle.api_key or None}
        if _bundle.api_base:
            _lm_kw["api_base"] = _bundle.api_base
        _title_msgs: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        _title_msgs = cast(
            List[Dict[str, Any]],
            _maybe_apply_dashscope_context_cache(cast(List[Mapping[str, Any]], _title_msgs), auxiliary_model),
        )
        # 不强制 tool_choice 指名函数——deepseek 等思考模式会因此 400。标题 agent 只有
        # suggest_conversation_title 一个工具，改 tool_choice="auto" + 循环：没调用工具就顶回去
        # 再要一次，直到拿到判断或试满。常态首轮即调用，无额外开销；供应商无关。
        title_usage: Optional[Dict[str, int]] = None
        parsed: Optional[Dict[str, Any]] = None
        for _attempt in range(3):
            with auxiliary_observation.observe(
                origin, stage="title", model=_bundle.logical_model_id,
                step=1, attempt=_attempt + 1,
            ) as observation:
                if _uses_custom_backend_for_auxiliary(_bundle.logical_model_id):
                    response = cast(
                        "ModelResponse",
                        _auxiliary_completion(
                            _bundle.logical_model_id,
                            messages=_title_msgs,
                            tools=TITLE_AGENT_TOOLS,
                            tool_choice="auto",
                            **temperature_kwargs(_lm_model, 0),
                        ),
                    )
                else:
                    with auxiliary_observation.endpoint(
                        auxiliary_observation.chat_endpoint(_lm_model, _bundle.api_base), "chat_completions",
                    ):
                        response = cast(
                            "ModelResponse",
                            litellm.completion(  # pyright: ignore[reportUnknownMemberType]
                                model=_lm_model,
                                messages=_title_msgs,
                                tools=TITLE_AGENT_TOOLS,
                                tool_choice="auto",
                                **temperature_kwargs(_lm_model, 0),
                                **_lm_kw,
                            ),
                        )
                title_usage = parse_usage_from_chunk_or_response(response)
                if not (hasattr(response, "choices") and response.choices):
                    if observation is not None:
                        observation.outcome = "missing_choices"
                    break
                ch0 = cast("Choices", response.choices[0])
                message = getattr(ch0, "message", None)
                tool_calls = getattr(message, "tool_calls", None)
                if tool_calls and len(tool_calls) > 0:
                    call = tool_calls[0]
                    if hasattr(call, "function") and hasattr(call.function, "arguments"):
                        raw_args = call.function.arguments
                        if isinstance(raw_args, str):
                            try:
                                parsed_raw = json.loads(raw_args)
                            except Exception:
                                parsed_raw = _parse_first_json_object(raw_args)
                            parsed = cast(Dict[str, Any], parsed_raw) if isinstance(parsed_raw, dict) else None
                        elif isinstance(raw_args, dict):
                            parsed = cast(Dict[str, Any], raw_args)
                if not isinstance(parsed, dict) and getattr(message, "content", None):
                    parsed_raw = _parse_first_json_object(str(getattr(message, "content", "")))
                    parsed = cast(Dict[str, Any], parsed_raw) if isinstance(parsed_raw, dict) else None
                if isinstance(parsed, dict):
                    break
                if observation is not None:
                    observation.outcome = "missing_decision"
                _title_msgs = _title_msgs + [
                    {"role": "user", "content": "你必须调用 suggest_conversation_title 工具返回判断，不要只输出普通文本，现在就调用它。"}
                ]
                parsed = None
        if not isinstance(parsed, dict):
            return (False, None, title_usage)
        need_update = bool(parsed.get("need_update") is True)
        new_title = str(parsed.get("new_title") or "").strip()
        if need_update and new_title:
            # 限制长度，避免异常长标题
            new_title = new_title[: 80]
            return (True, new_title, title_usage)
        return (False, None, title_usage)
    except Exception as e:
        # 带上异常类型，便于跟 smart_summary 同款问题（owner 丢失→Missing credentials）对齐排查，
        # 不再只留一句笼统的"调用失败"。
        logger.warning(
            f"[{request_id}] {cast(Callable[[float], str], get_time_offset)(request_start_time)} "
            f"标题 agent 调用失败: {type(e).__name__}",
            exc_info=False,
        )
        return (False, None, None)

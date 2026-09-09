"""run 收尾时的消息落位与标题判定。

从 chat_stream 的 153 行 ``_k_finish_run`` 里拆出的纯逻辑部分。这里几个函数都
只操作传入的 messages / meta，不碰 Redis、不发事件，因此可以直接单测。

``land_final_assistant_message`` 是 2026-07-21 那个"继续生成内容拼两遍"bug 的
案发地：它有三条互斥落位路径（新增 / 追加 / 覆盖），当时靠端到端才发现走错。
现在每条路径一个单测钉住。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, cast

from agent.conversation_system.message_normalize import _extract_text_from_message_content  # pyright: ignore[reportPrivateUsage]

# land_final_assistant_message 的落位结果标签（便于日志与断言）
LANDED_NONE = "none"        # 无正文也无思考 → 什么都不做
LANDED_APPEND = "append"    # 追加为新的一条 assistant
LANDED_CONCAT = "concat"    # 续写：拼到尾条已有内容之后
LANDED_REPLACE = "replace"  # 覆盖尾条内容


def drop_kernel_appended_tail(messages: List[Dict[str, Any]], run_id: str) -> bool:
    """摘掉框架循环替本 run 追加的那条纯文本 assistant 尾轮。

    框架 ``AgentLoop.run()`` 每步都会 append assistant 轮（含纯文本尾轮），而收尾
    整形假设尾轮尚未落位（历史上内联循环只 append 带 tool_calls 的轮）。不摘掉，
    ``land_final_assistant_message`` 就会把同一段内容再落一次 —— 覆盖模式下看不出
    （覆盖成同值），续写模式下就是内容拼两遍 + 多留一条消息。

    按 ``run_id`` 认定归属，避免误摘上一轮遗留的 assistant（续写场景的前半截）。
    返回是否真的摘掉了一条。
    """
    if not messages:
        return False
    tail = messages[-1]
    if (
        tail.get("role") == "assistant"
        and not tail.get("tool_calls")
        and tail.get("run_id") == run_id
    ):
        messages.pop()
        return True
    return False


def land_final_assistant_message(
    messages: List[Dict[str, Any]],
    *,
    text: str,
    reasoning: str,
    call_meta: Optional[Dict[str, Any]],
    continue_agent: bool,
    build_message: Callable[[str], Dict[str, Any]],
) -> str:
    """把本 run 的最终 assistant 正文落到 messages 尾部，返回落位方式标签。

    三条互斥路径：
      * 尾条不是"纯文本 assistant"（空历史 / 尾条是 user 或 tool / 尾条带 tool_calls）
        → 追加新的一条（``LANDED_APPEND``）
      * 尾条是纯文本 assistant 且本次是"继续生成" → 拼到其内容之后（``LANDED_CONCAT``）。
        必须是拼接而非覆盖：尾条是上一轮被打断的半截，覆盖会让前半截永久消失。
      * 尾条是纯文本 assistant 且非继续生成 → 覆盖其内容（``LANDED_REPLACE``），
        因为那条是本轮自己的占位。
    正文与思考皆空时不落位（``LANDED_NONE``）。
    """
    if not text and not (reasoning or "").strip():
        return LANDED_NONE

    tail_raw = messages[-1] if messages else None
    if not isinstance(tail_raw, dict):
        messages.append(build_message(text or ""))
        return LANDED_APPEND
    tail = tail_raw
    tail_is_plain_assistant = (
        tail.get("role") == "assistant"
        and not tail.get("tool_calls")
    )
    if not tail_is_plain_assistant:
        messages.append(build_message(text or ""))
        return LANDED_APPEND

    if continue_agent:
        tail["content"] = (tail.get("content") or "") + (text or "")
        landed = LANDED_CONCAT
    else:
        tail["content"] = text
        landed = LANDED_REPLACE

    if (reasoning or "").strip():
        tail["reasoning_content"] = reasoning
    elif "reasoning_content" in tail:
        del tail["reasoning_content"]
    if call_meta:
        tail.setdefault("metadata", {})["llm"] = call_meta
    return landed


def build_title_agent_input(final_messages: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """标题 agent 的输入：只保留 user/assistant 的纯文本。"""
    return [
        {"role": m["role"], "content": _extract_text_from_message_content(m.get("content") or "")}
        for m in final_messages
        if m.get("role") in ("user", "assistant")
    ]


def should_run_title_agent(
    meta: Dict[str, Any], final_messages: List[Dict[str, Any]]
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
        current = sum(1 for m in final_messages if m.get("role") == "user")
        if current - base < 3:
            return False
    return True


def prepare_history_revision_sse_after_tool_step_save(
    conversation_id: str,
    meta: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """
    在 chat_v2 每步工具轮次写入 Redis 前调用：若本轮对会话做了「流式中不可见」的持久化修订，
    则消费 meta['_history_revision']，递增 history_revision_seq，并返回待下发的 SSE 负载。

    协议：type=history_revision，action=refetch_messages 表示客户端宜重新拉取 GET 会话以与 canonical 对齐。
    """
    raw_hr = meta.pop("_history_revision", None)
    if not raw_hr:
        return None
    seq = int(meta.get("history_revision_seq") or 0) + 1
    meta["history_revision_seq"] = seq
    reason = cast(Dict[str, Any], raw_hr).get("reason") if isinstance(raw_hr, dict) else str(raw_hr or "unspecified")
    return {
        "type": "history_revision",
        "conversation_id": conversation_id,
        "seq": seq,
        "reason": reason,
        "action": "refetch_messages",
    }

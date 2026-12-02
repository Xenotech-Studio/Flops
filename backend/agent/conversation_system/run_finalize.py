"""run 收尾时的消息落位。

从 chat_stream 的 153 行 ``_k_finish_run`` 里拆出的纯逻辑部分。这里几个函数都
只操作传入的 messages / meta，不碰 Redis、不发事件，因此可以直接单测。
（标题触发与输入整形已并入 ``title_agent``——那才是它们的归属。）

前两个函数是「三重累积器」的补丁：框架循环每步 append assistant 轮，而收尾整形
假设尾轮尚未落位，于是要先摘再落。2026-09-10 已退役产品层重复维护的那份平行累积器
（``FlopsRunner.on_chunk`` 曾自己另攒一份正文/思考/tool_call，现在统一读框架
``Runner.stream_acc``）——但这两个函数本身**还没**删掉：`_finish_run` 是否能完全
信任框架每步 `build_reply()` 已经落好尾轮（从而整个跳过这里的摘+落），还没有验证
过"末步走 skip_llm 且 text/reasoning 皆空"这类边界（`Runner.build_reply` 默认在
这种情况下返回 `None` 不落轮，而 `FlopsRunner.build_reply` 目前无条件返回字典，
两者是否等价未经检验）。留作下一步。``prepare_history_revision_sse_after_tool_step_save``
是产品自己的 SSE 协议，与累积器无关，会一直留着。

``land_final_assistant_message`` 是 2026-07-21 那个"继续生成内容拼两遍"bug 的
案发地：它有三条互斥落位路径（新增 / 追加 / 覆盖），当时靠端到端才发现走错。
现在每条路径一个单测钉住。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, MutableSequence, Optional, cast

# land_final_assistant_message 的落位结果标签（便于日志与断言）
LANDED_NONE = "none"        # 无正文也无思考 → 什么都不做
LANDED_APPEND = "append"    # 追加为新的一条 assistant
LANDED_CONCAT = "concat"    # 续写：拼到尾条已有内容之后
LANDED_REPLACE = "replace"  # 覆盖尾条内容


def drop_kernel_appended_tail(messages: MutableSequence[Dict[str, Any]], run_id: str) -> bool:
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
    # New per-call records are updated in place by identity below, retaining _msg_id.
    if tail.get("metadata", {}).get("llm", {}).get("request_id"):
        return False
    if (
        tail.get("role") == "assistant"
        and not tail.get("tool_calls")
        and tail.get("run_id") == run_id
    ):
        messages.pop()
        return True
    return False


def land_final_assistant_message(
    messages: MutableSequence[Dict[str, Any]],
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
      * 尾条属于其它 run（包括没有 run_id 的历史消息）→ 追加，保留原消息身份。
      * 尾条是本 run 的纯文本 assistant 且继续生成 → 拼接（``LANDED_CONCAT``）。
      * 尾条是本 run 的纯文本 assistant 且非继续生成 → 覆盖（``LANDED_REPLACE``），
        因为那条是本轮自己的占位。
    正文与思考皆空时不落位（``LANDED_NONE``）。
    """
    if not text and not (reasoning or "").strip():
        return LANDED_NONE

    incoming = build_message(text or "")
    tail_raw = messages[-1] if messages else None
    if not isinstance(tail_raw, dict):
        messages.append(incoming)
        return LANDED_APPEND
    tail = tail_raw
    tail_is_plain_assistant = (
        tail.get("role") == "assistant"
        and not tail.get("tool_calls")
        and bool(incoming.get("run_id"))
        and tail.get("run_id") == incoming.get("run_id")
    )
    if not tail_is_plain_assistant:
        messages.append(incoming)
        return LANDED_APPEND

    incoming_id = (call_meta or {}).get("request_id")
    tail_id = tail.get("metadata", {}).get("llm", {}).get("request_id")
    if incoming_id or tail_id:
        if not incoming_id or incoming_id != tail_id:
            messages.append(incoming)
            return LANDED_APPEND
        # Same attempt's final snapshot replaces its own partial, never concatenates.
        tail["content"] = incoming.get("content", "")
        for key in ("reasoning_content", "reasoning_seconds"):
            if key in incoming:
                tail[key] = incoming[key]
            else:
                tail.pop(key, None)
        tail.setdefault("metadata", {})["llm"] = call_meta
        return LANDED_REPLACE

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

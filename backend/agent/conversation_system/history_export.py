"""
与 server.py chat_stream 中发给 LLM 的 history 处理一致（上下文字段展开 + 工具条剥离），
供管理端导出「模型侧看到的消息列表」时复用，避免与线分叉。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, cast

from agent.llm_system.terminal_normalize import normalize_tool_result_terminal_fields
from agent.llm_system.visual_widget_wire import strip_show_visual_widget_code

from agent.llm_system.reasoning_wire import extract_canonical_reasoning_text


def strip_read_pages_display_only_for_llm(input_obj: Any) -> Any:
    """移除 read_page 等工具结果中的 page_preview_data_url，与 chat 内线上一致。"""
    if input_obj is None:
        return None
    if isinstance(input_obj, list):
        return [strip_read_pages_display_only_for_llm(x) for x in cast(List[Any], input_obj)]
    if isinstance(input_obj, dict):
        input_obj = cast(Dict[str, Any], input_obj)
        out: Dict[str, Any] = {}
        for k, v in input_obj.items():
            if k == "page_preview_data_url":
                continue
            out[k] = strip_read_pages_display_only_for_llm(v)
        return out
    return input_obj


def _strip_to_llm_wire_message(m: Dict[str, Any]) -> Dict[str, Any]:
    """仅保留 OpenAI/LiteLLM 线路可识别的字段。"""
    out: Dict[str, Any] = {}
    for _k in ("role", "content", "tool_calls", "tool_call_id", "name"):
        if _k in m:
            out[_k] = m[_k]
    if m.get("role") == "assistant":
        r = extract_canonical_reasoning_text(m)
        if r:
            out["reasoning_content"] = r
    return out


def build_llm_messages_with_read_pages_stripped(
    messages: Optional[List[Any]],
) -> List[Any]:
    """
    在 build_llm_messages_with_context_projection 产出的消息列表上，
    对 read_page / search_engine 等做与 chat 相同的裁剪后再发给模型。
    """
    if not messages:
        return []
    # tool_call_id -> tool_name
    id_to_tool_name: Dict[str, str] = {}
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        m = cast(Dict[str, Any], m)
        if m.get("role") != "assistant":
            continue
        tcs = m.get("tool_calls")
        if not isinstance(tcs, list):
            continue
        tcs = cast(List[Any], tcs)
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            tc = cast(Dict[str, Any], tc)
            tc_id = tc.get("id") or tc.get("tool_call_id")
            fn = tc.get("function")
            fn_name = cast(Dict[str, Any], fn).get("name") if isinstance(fn, dict) else None
            if tc_id and fn_name:
                id_to_tool_name[str(tc_id)] = str(fn_name)

    out: List[Any] = []
    for m in messages or []:
        if not isinstance(m, dict):
            out.append(m)
            continue
        m = cast(Dict[str, Any], m)
        if m.get("role") != "tool":
            out.append(_strip_to_llm_wire_message(m))
            continue

        tool_call_id = m.get("tool_call_id")
        tool_name = id_to_tool_name.get(str(tool_call_id)) if tool_call_id is not None else None
        raw_content = m.get("content")
        if not isinstance(raw_content, str) or not raw_content.strip():
            out.append(_strip_to_llm_wire_message(m))
            continue

        if tool_name in ("fetch_url_rendered", "read_page_subagent", "read_pages"):
            try:
                parsed = json.loads(raw_content)
                sanitized = strip_read_pages_display_only_for_llm(parsed)
                mm = _strip_to_llm_wire_message(dict(m))
                mm["content"] = json.dumps(sanitized, ensure_ascii=False)
                out.append(mm)
            except Exception:
                out.append(_strip_to_llm_wire_message(m))
            continue
        if tool_name == "search_engine":
            try:
                parsed = json.loads(raw_content)
                if isinstance(parsed, dict) and "results_by_query" in parsed:
                    parsed = {k: v for k, v in cast(Dict[str, Any], parsed).items() if k != "results_by_query"}
                mm = _strip_to_llm_wire_message(dict(m))
                mm["content"] = json.dumps(parsed, ensure_ascii=False)
                out.append(mm)
            except Exception:
                out.append(_strip_to_llm_wire_message(m))
            continue
        # show_visual：与线上 wire_prep 同款——图卡代码不进模型上下文，只留标题与体量
        if tool_name == "show_visual":
            try:
                parsed = json.loads(raw_content)
                sanitized = strip_show_visual_widget_code(parsed)
                mm = _strip_to_llm_wire_message(dict(m))
                mm["content"] = json.dumps(sanitized, ensure_ascii=False)
                out.append(mm)
            except Exception:
                out.append(_strip_to_llm_wire_message(m))
            continue
        if tool_name in ("local_exec_command", "local_cursor_agent"):
            try:
                parsed = json.loads(raw_content)
                if isinstance(parsed, dict):
                    sanitized = normalize_tool_result_terminal_fields(parsed, keep_sgr=True)
                    mm = _strip_to_llm_wire_message(dict(m))
                    mm["content"] = json.dumps(sanitized, ensure_ascii=False)
                    out.append(mm)
                else:
                    out.append(_strip_to_llm_wire_message(m))
            except Exception:
                out.append(_strip_to_llm_wire_message(m))
            continue
        out.append(_strip_to_llm_wire_message(m))
    return out


def _reorder_single_tool_call_name_first(tc: Any) -> Any:
    """
    导出用：每条 tool_call 的首个键为 name（工具名），便于在 JSON 中快速扫读；
    与线上发给 LLM 的字段集合一致，仅键序为导出处特化。
    """
    if not isinstance(tc, dict):
        return tc
    tc = cast(Dict[str, Any], tc)
    fn = tc.get("function")
    tool_name = ""
    fn_out: Optional[Dict[str, Any]] = None
    if isinstance(fn, dict):
        fn = cast(Dict[str, Any], fn)
        tool_name = str(fn.get("name") or "")
        fn_out = {}
        if "name" in fn:
            fn_out["name"] = fn["name"]
        for fk, fv in fn.items():
            if fk != "name":
                fn_out[fk] = fv
    out: Dict[str, Any] = {}
    out["name"] = tool_name
    for k in ("id", "type", "index"):
        if k in tc:
            out[k] = tc[k]
    if fn_out is not None:
        out["function"] = fn_out
    elif "function" in tc:
        out["function"] = tc["function"]
    for k, v in tc.items():
        if k in out or k == "function":
            continue
        out[k] = v
    return out


def tool_calls_name_first_in_messages(messages: Optional[List[Any]]) -> List[Any]:
    """对 assistant 消息中的 tool_calls 应用 _reorder_single_tool_call_name_first。"""
    if not messages:
        return []
    result: List[Any] = []
    for m in messages:
        if not isinstance(m, dict):
            result.append(m)
            continue
        m = cast(Dict[str, Any], m)
        tcs = m.get("tool_calls")
        if not isinstance(tcs, list) or not tcs:
            result.append(m)
            continue
        new_m: Dict[str, Any] = {**m, "tool_calls": [_reorder_single_tool_call_name_first(x) for x in cast(List[Any], tcs)]}
        result.append(new_m)
    return result


def build_admin_llm_export_how(export_mode: str) -> str:
    """
    写入导出 JSON 的一段说明：本导出在代码里如何生成、开发问答时请先读源码。
    """
    em = export_mode if export_mode in ("expanded", "llm_projection") else "expanded"
    mode_core = (
        "当前 export_mode=expanded：先经 tools/conversation_context_compress.py 的 expand_canonical_to_llm_messages 全量展开（user metadata 的格式化与 server._format_message_metadata_for_llm_export 及 chat 一致），不含上下文压缩摘要；"
        if em == "expanded"
        else (
            "当前 export_mode=llm_projection：与在线 chat 同路径，system / tools schema 尺寸取 run 落库的 "
            "context_projection_snapshot，由 tools/conversation_context_compress.py 的 "
            "build_llm_messages_with_context_projection 做摘要+尾部；"
        )
    )
    return (
        "本文件由 Flops 仓库 server.py 中 GET /api/admin/conversation-llm-history-export（函数 admin_conversation_llm_history_export）生成；"
        + mode_core
        + "随后统一走 tools/llm_history_export.py 的 build_llm_messages_with_read_pages_stripped（读页/搜索/终端等条与主对话发 LLM 前一致），"
        "再经 tool_calls_name_first_in_messages 仅对导出 JSON 把每条 tool_calls 的首键调为 name 便于阅读。"
        "本导出不含每轮请求前动态拼出的主 system（见 server 内 build_chat_system_prompt_content 与流式里 litellm 调用）。"
        "凡需根据本 JSON 讨论实现、排错或与线上一致性有关的开发问题，请先在仓库中阅读上述文件与函数源码，不要仅凭本段话推断。"
    )

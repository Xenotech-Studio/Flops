"""
工具内调用 stream_sink(...) 时传入的 delta 形状（与 FlopsWeb mergeToolResultChunk 一致）。

边界说明：
- 框架负责：聊天 SSE 上 tool_result_chunk / tool_result 的收发顺序。
- 工具负责：在业务合适时机调用 stream_sink；本模块仅提供拼 delta 的便捷函数。

delta 可含：
- stdout_append: str
- set: dict（与当前 result 根级浅合并）
- patches: [{ op: append|set, path, value }]；path 点分
- readings_by_url: fetch_url_rendered(summarize=true) 流式合并进 result.readings；含 phase（opening/reading/llm/done）、loading、llm_raw（流式 JSON 文本）、完成后 summary/takeaway/links
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, cast


def stream_stdout_append(chunk: str) -> Dict[str, Any]:
    return {"stdout_append": chunk}


def stream_set_root(updates: Dict[str, Any]) -> Dict[str, Any]:
    return {"set": updates}


def stream_patch_append(path: str, value: str) -> Dict[str, Any]:
    return {"patches": [{"op": "append", "path": path, "value": value}]}


def stream_patch_set(path: str, value: Any) -> Dict[str, Any]:
    return {"patches": [{"op": "set", "path": path, "value": value}]}


def stream_patches(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"patches": list(items)}


def emit(
    sink: Optional[Callable[[Dict[str, Any]], None]],
    *parts: Dict[str, Any],
) -> None:
    """合并多个 delta 片段后调用 sink（忽略 None）。"""
    if sink is None or not parts:
        return
    merged: Dict[str, Any] = {}
    for p in parts:
        if not p:
            continue
        if "stdout_append" in p:
            merged["stdout_append"] = (merged.get("stdout_append") or "") + (p["stdout_append"] or "")
        if isinstance(p.get("set"), dict):
            ms = merged.setdefault("set", {})
            ms.update(cast(Dict[str, Any], p["set"]))
        if p.get("patches"):
            merged.setdefault("patches", []).extend(p["patches"])
    if merged:
        sink(merged)

"""发往 LLM 前的 wire 预处理（纯函数）：非视觉模型剥图占位、tool_calls 响应
补齐/归位。原 server.py wire 修复簇，Run 统一第 8 步随 build_request 迁移搬家。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Set

from llm_system.vision_caps import get_model_vision_capabilities

_NONVISION_IMAGE_PLACEHOLDER_TEXT = (
    "[图片已隐藏 — 当前模型不支持视觉。可用 read_image(url=\"<该图直链>\", question=...) "
    "让我通过视觉模型查看这张图;或切回支持视觉的模型后可直接看到原图]"
)


def _nonvision_image_placeholder_text_for_url(url: str) -> str:
    """非视觉模型的图片占位文案：把该图的 COS 直链拼进去，让模型能用它调 read_image。
    url 为空时退回通用文案（不暴露 url，模型仍知道可切视觉模型）。"""
    u = (url or "").strip()
    if not u:
        return _NONVISION_IMAGE_PLACEHOLDER_TEXT
    return (
        f"[图片已隐藏 — 当前模型不支持视觉。用 read_image(url=\"{u}\", question=...) "
        f"让我通过视觉模型查看这张图;或切回支持视觉的模型后可直接看到原图]"
    )


def strip_image_url_parts_for_nonvision_model(
    messages: List[Any], model_id: str
) -> List[Any]:
    """非视觉模型时把所有 message.content 里的 image_url part 替换成文字占位。

    视觉判定走 _get_model_vision_capabilities;任一分支 supports=True 即视觉,
    本函数 no-op 原样返回输入 list(零拷贝)。无 image_url 的消息亦原样返回。
    """
    caps = get_model_vision_capabilities(model_id)
    if caps.get("image_understanding", {}).get("supports") or caps.get("text_reading", {}).get("supports"):
        return messages

    def _is_image_part(p: Any) -> bool:
        return isinstance(p, dict) and p.get("type") == "image_url"

    # quick scan 先决定要不要拷
    has_any = False
    for m in messages:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, list) and any(_is_image_part(p) for p in c):
            has_any = True
            break
    if not has_any:
        return messages

    out: List[Any] = []
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        c = m.get("content")
        if not isinstance(c, list) or not any(_is_image_part(p) for p in c):
            out.append(m)
            continue
        new_parts: List[Any] = []
        for p in c:
            if _is_image_part(p):
                _iu = p.get("image_url")
                _url = ""
                if isinstance(_iu, dict):
                    _url = str(_iu.get("url") or "").strip()
                elif isinstance(_iu, str):
                    _url = _iu.strip()
                new_parts.append({"type": "text", "text": _nonvision_image_placeholder_text_for_url(_url)})
            else:
                new_parts.append(p)
        new_msg = dict(m)
        new_msg["content"] = new_parts
        out.append(new_msg)
    return out


# 发往 LLM 前的兜底：OpenAI/DeepSeek 强校验「assistant.tool_calls 必须紧跟每个 tool_call_id 的 tool 响应」。
# 历史里可能因打断竞态留下悬空 tool_calls（assistant 已落、tool 响应未落，如 LLM 刚生成完 tool_calls 即被
# task.cancel）。这里就地为缺失的 tool_call_id 补一条合成 tool 行，避免 400 invalid_request_error。
# 只作用于发往模型的副本，不改 canonical 存储（前端 coalesce 仍按原样显示）。
_DANGLING_TOOL_CALL_FILLER = json.dumps(
    {"cancelled": True, "error": "[工具调用未完成：历史打断残留，已补占位]"}, ensure_ascii=False
)


def balance_tool_calls_for_wire(messages: Any) -> Any:
    """为每个 assistant.tool_calls 补齐/归位后继 tool 响应。

    两类历史损伤都在这里就地修复（只改发往模型的副本，不改 canonical 存储）：
    1. 悬空 tool_calls：响应缺失的 id 补合成 tool 行；
    2. tool 响应被非 tool 消息切断（如旧版 skill 注入在并行 tool_calls 循环内插了
       isMeta user）：把本段（到下一条 assistant 为止）内 id 匹配的 tool 消息提前到
       紧跟 assistant 之后，被夹的其他消息按原相对顺序后移。
    """
    if not isinstance(messages, list) or not messages:
        return messages
    out: List[Dict[str, Any]] = []
    n = len(messages)
    i = 0
    while i < n:
        m = messages[i]
        out.append(m)
        if (
            isinstance(m, dict)
            and m.get("role") == "assistant"
            and isinstance(m.get("tool_calls"), list)
            and m.get("tool_calls")
        ):
            want_ids: List[str] = []
            for tc in m["tool_calls"]:
                if isinstance(tc, dict):
                    _tid = str(tc.get("id") or "").strip()
                    if _tid:
                        want_ids.append(_tid)
            # 段边界：到下一条 assistant（或末尾）为止
            seg_end = i + 1
            while seg_end < n and not (
                isinstance(messages[seg_end], dict) and messages[seg_end].get("role") == "assistant"
            ):
                seg_end += 1
            matched: List[Dict[str, Any]] = []
            rest: List[Any] = []
            responded: Set[str] = set()
            for j in range(i + 1, seg_end):
                mj = messages[j]
                _tid = (
                    str(mj.get("tool_call_id") or "").strip()
                    if isinstance(mj, dict) and mj.get("role") == "tool"
                    else ""
                )
                if _tid and _tid in want_ids and _tid not in responded:
                    matched.append(mj)
                    responded.add(_tid)
                else:
                    rest.append(mj)
            out.extend(matched)
            for _tid in want_ids:
                if _tid not in responded:
                    out.append(
                        {"role": "tool", "tool_call_id": _tid, "content": _DANGLING_TOOL_CALL_FILLER}
                    )
            out.extend(rest)
            i = seg_end
            continue
        i += 1
    return out


__all__ = ["balance_tool_calls_for_wire", "strip_image_url_parts_for_nonvision_model"]

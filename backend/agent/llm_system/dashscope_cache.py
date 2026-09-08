"""
DashScope（百炼）OpenAI 兼容 Chat Completions 的显式上下文缓存（Context Cache）。

文档：千问模型的 Context Cache（OpenAI 兼容 / messages 中 cache_control）。
- 在 system 与「最后一条 user」的文本块上打标，利于长 system 与多轮前缀复用。
- 显式缓存与隐式缓存互斥；仅对部分模型开放，见 model_supports_explicit_context_cache。
- 凡已在 Flops 中接入缓存且模型在供应商侧支持时，默认开启，无需额外配置。
"""
from __future__ import annotations

import copy
from typing import Any, Dict, List, Mapping, MutableMapping, Union, cast

# 与阿里云文档「显式缓存 → 支持的模型」对齐（dashscope/ 后的 API 模型名前缀）
# https://help.aliyun.com/zh/model-studio/context-cache
_SUPPORTED_MODEL_ROOTS: tuple[str, ...] = (
    "qwen3.7-max",
    "qwen3-max",
    "qwen3.6-plus",
    "qwen3.5-plus",
    "qwen-plus",
    "qwen3.5-flash",
    "qwen-flash",
    "qwen3-coder-plus",
    "qwen3-coder-flash",
    "qwen3-vl-plus",
    "deepseek-v3.2",
    "kimi-k2.5",
)

_CACHE_CONTROL = {"type": "ephemeral"}


def _strip_dashscope_prefix(logical_model_id: str) -> str:
    mid = (logical_model_id or "").strip().lower()
    if mid.startswith("dashscope/"):
        return mid[len("dashscope/") :].strip()
    return mid


def model_supports_explicit_context_cache(logical_model_id: str) -> bool:
    """是否属于百炼文档中支持显式 Context Cache 的模型（qwen-turbo / qwen-max / qwen3.5-27b 等不在列表内）。"""
    name = _strip_dashscope_prefix(logical_model_id)
    if not name:
        return False
    for root in _SUPPORTED_MODEL_ROOTS:
        if name == root or name.startswith(root + "-"):
            return True
    return False


def _attach_cache_last_text_block(content: Any) -> Any:
    """在最后一个 type==text 的块上设置 cache_control；字符串则转为单块列表。"""
    if isinstance(content, str):
        return [
            {
                "type": "text",
                "text": content,
                "cache_control": dict(_CACHE_CONTROL),
            }
        ]
    if isinstance(content, list):
        content = cast(List[Any], content)
        out: List[Any] = []
        for block in content:
            if isinstance(block, dict):
                out.append(dict(cast(Dict[str, Any], block)))
            else:
                out.append(block)
        for j in range(len(out) - 1, -1, -1):
            b = out[j]
            if isinstance(b, MutableMapping):
                b = cast(Dict[str, Any], b)
                if b.get("type") == "text" and "text" in b:
                    b["cache_control"] = dict(_CACHE_CONTROL)
                    break
        return out
    return content


def apply_explicit_cache_markers(messages: List[Mapping[str, Any]]) -> List[dict[str, Any]]:
    """
    深拷贝 messages 并写入 cache_control：
    - 首条 role==system 的消息：在最后一个 text 块上打标（长 system 前缀缓存）。
    - 最后一条 role==user 的消息：在最后一个 text 块上打标（多轮对话文档推荐）。
    单次请求最多 4 个标记位；此处最多使用 2 个。
    """
    out: List[dict[str, Any]] = copy.deepcopy(messages)  # type: ignore[arg-type]
    if not out:
        return out
    for msg in out:
        if (msg.get("role") or "") == "system":
            msg["content"] = _attach_cache_last_text_block(msg.get("content"))
            break
    for idx in range(len(out) - 1, -1, -1):
        if (out[idx].get("role") or "") == "user":
            out[idx]["content"] = _attach_cache_last_text_block(out[idx].get("content"))
            break
    return out


def maybe_apply_dashscope_context_cache(
    messages: List[Mapping[str, Any]],
    logical_model_id: str,
) -> Union[List[Mapping[str, Any]], List[dict[str, Any]]]:
    """
    非 dashscope、或模型不在 Flops 已支持的缓存白名单内：原样返回 messages（同一引用）。
    否则返回带 cache_control 的新列表（深拷贝）。
    """
    mid = (logical_model_id or "").strip()
    if not mid.startswith("dashscope/"):
        return messages
    if not model_supports_explicit_context_cache(mid):
        return messages
    return apply_explicit_cache_markers(messages)


__all__ = [
    "apply_explicit_cache_markers",
    "maybe_apply_dashscope_context_cache",
    "model_supports_explicit_context_cache",
]

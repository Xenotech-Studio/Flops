"""Message normalization, attachments, vision-inject and ref markers.

Turns raw client chat messages into canonical/LLM message shapes: multimodal
normalization, flops_attachment extraction + meta rendering, agent-vision
injection, flops_refs, ``[[ref:...]]`` marker expansion, regenerate/interrupt
handling, and recent-dialog context collection.  Split out of tool_defs.py.

Server-local deps are late-bound (injected by server.py at startup):
``_enqueue_video_preview_job``, ``_send_run_tool_and_wait_stream``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, cast

from fastapi import HTTPException
from infra.upload_metadata import get_upload_metadata

from .message_crypto import clear_message_flops_refs, replace_message_flops_refs
from .message_metadata import format_message_metadata as format_message_metadata
from .conversation_refs import KINDS as CONVERSATION_REF_KINDS, normalize_ref, resolve_meta_refs

logger = logging.getLogger(__name__)

# ── late-bound server globals (set by server.py startup wiring) ──
_enqueue_video_preview_job: Any = None
_send_run_tool_and_wait_stream: Any = None
_can_read_local_file_on_executor: Optional[Callable[[str, str], bool]] = None


def _extract_text_from_message_content(content: Any) -> str:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被多个 conversation_system 模块及 tools/title_agent.py、tools/sensitive_review.py、server.py 引用
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        content = cast(List[Any], content)
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict):
                item = cast(Dict[str, Any], item)
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
            elif isinstance(item, str):
                parts.append(item.strip())
        return "\n".join([p for p in parts if p]).strip()
    return str(content or "")


def _chat_multimodal_max_images() -> int:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/request_intent.py / server.py 引用
    try:
        return max(1, int((os.getenv("FLOPS_CHAT_MULTIMODAL_MAX_IMAGES") or "8").strip() or "8"))
    except (TypeError, ValueError):
        return 8


def _normalize_client_chat_message(raw: Any) -> Any:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/request_intent.py / server.py 引用
    """
    chat_v2 /chat 的 message 字段：兼容纯字符串，或 OpenAI 多模态 content 数组    （text + image_url，图片一般为 COS 等 HTTPS URL）。
    """
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list):
        raw = cast(List[Any], raw)
        out: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            item = cast(Dict[str, Any], item)
            t = item.get("type")
            if t == "text":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    out.append({"type": "text", "text": txt.strip()})
            elif t == "image_url":
                iu = item.get("image_url")
                url: Optional[str] = None
                if isinstance(iu, str) and iu.strip():
                    url = iu.strip()
                elif isinstance(iu, dict):
                    iu = cast(Dict[str, Any], iu)
                    u = iu.get("url")
                    if isinstance(u, str) and u.strip():
                        url = u.strip()
                if url:
                    out.append({"type": "image_url", "image_url": {"url": url}})
        return out
    return str(raw).strip()


FLOPS_ATTACHMENT_PART_TYPE = "flops_attachment"


def _extract_flops_attachments_from_raw_message(raw: Any) -> List[Dict[str, Any]]:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/request_intent.py / server.py 引用
    """统一提取原始图片地址和显式附件；按 URL 去重，图片优先使用上传记录。

    image_url 指向上传原件；本函数在 wire 的缩放/base64 转换前运行。
    data/blob/file URI 只能用于视觉或客户端，不伪装成可下载附件。
    """
    if not isinstance(raw, list):
        return []
    parts = [cast(Dict[str, Any], item) for item in cast(List[Any], raw) if isinstance(item, dict)]
    explicit: Dict[str, Dict[str, Any]] = {}
    for item in parts:
        if item.get("type") != FLOPS_ATTACHMENT_PART_TYPE:
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        row: Dict[str, Any] = {"url": url, "filename": str(item.get("filename") or "attachment").strip() or "attachment"}
        mt = item.get("mime_type")
        if isinstance(mt, str) and mt.strip():
            row["mime_type"] = mt.strip()
        explicit.setdefault(url, row)
    out: Dict[str, Dict[str, Any]] = {}
    for item in parts:
        if item.get("type") == FLOPS_ATTACHMENT_PART_TYPE:
            url = str(item.get("url") or "").strip()
            if url in explicit:
                out.setdefault(url, explicit[url])
        elif item.get("type") == "image_url":
            iu = item.get("image_url")
            value = cast(Dict[str, Any], iu).get("url") if isinstance(iu, dict) else iu
            if not isinstance(value, str) or not value.strip():
                continue
            url = value.strip()
            try:
                parsed = urlsplit(url)
            except ValueError:
                continue
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                continue
            filename = unquote(parsed.path.rsplit("/", 1)[-1]) or "image"
            row = {"url": url, "filename": filename}
            mime = mimetypes.guess_type(filename)[0]
            if mime and mime.startswith("image/"):
                row["mime_type"] = mime
            row.update(explicit.get(url, {}))
            row.update(get_upload_metadata(url))
            out[url] = row
    return list(out.values())


def with_user_attachment_context(
    messages: List[Dict[str, Any]], *, wire_only: bool = False,
) -> List[Dict[str, Any]]:
    """给用户图片补 metadata 和文本引用；纯投影，不改历史索引或视觉内容。

    用于旧历史回放及队列消费。邻接的已有附件提示按 URL 去重；投影后
    isMeta 标记可能已被剥离，因此同时识别既有系统附件提示的固定前缀。
    """
    out: List[Dict[str, Any]] = []
    for i, msg in enumerate(messages):
        if msg.get("role") != "user" or msg.get("isMeta"):
            out.append(msg)
            continue
        content = msg.get("content")
        if wire_only and _extract_text_from_message_content(content).startswith("[系统元信息"):
            out.append(msg)
            continue
        metadata = msg.get("metadata")
        meta = dict(cast(Dict[str, Any], metadata)) if isinstance(metadata, dict) else {}
        raw = list(cast(List[Any], content)) if isinstance(content, list) else []
        stored = meta.get("flops_attachments")
        if isinstance(stored, list):
            raw.extend({**cast(Dict[str, Any], a), "type": FLOPS_ATTACHMENT_PART_TYPE}
                       for a in cast(List[Any], stored) if isinstance(a, dict))
        attachments = _extract_flops_attachments_from_raw_message(raw)
        if not attachments:
            out.append(msg)
            continue
        meta["flops_attachments"] = attachments
        out.append(msg if wire_only else {**msg, "metadata": meta})
        mentioned: set[str] = set()
        for j in range(i + 1, len(messages)):
            following = messages[j]
            text = following.get("content")
            if following.get("role") == "system":
                continue
            if (following.get("role") != "user" or not isinstance(text, str)
                    or not text.startswith("[系统元信息 · 非用户原话] 本轮用户在聊天中附带以下")):
                break
            mentioned.update(line.strip()[5:] for line in text.splitlines() if line.strip().startswith("URL: "))
        missing = [a for a in attachments if a["url"] not in mentioned]
        if missing:
            hint: Dict[str, Any] = {"role": "user", "content": _format_flops_attachment_is_meta_content(missing)}
            if not wire_only:
                hint["isMeta"] = True
            out.append(hint)
    return out


def _format_flops_attachment_is_meta_content(items: List[Dict[str, Any]]) -> str:
    """紧挨用户正式消息之后注入的 isMeta user，供 LLM 读取附件 URL/文件名（非用户口吻）。

    含图片时：图片同时也走视觉通道 image_url，此处的 URL 是给工具调用用的（如
    `doc_attach_file_from_url(as_image=true, source_url=...)` 把图转存进 FlowDoc）。
    """
    has_image = any(str(it.get("mime_type") or "").lower().startswith("image/") for it in items)
    if has_image:
        header = (
            "[系统元信息 · 非用户原话] 本轮用户在聊天中附带以下图片 / 文件附件"
            "（已通过 COS 托管；图片同时也走视觉通道，下方 URL 主要供工具调用用，"
            "如 `doc_attach_file_from_url(as_image=true, source_url=...)` 转存进 FlowDoc；"
            "若需阅读非图片正文请用可访问 URL 的工具拉取）："
        )
    else:
        header = (
            "[系统元信息 · 非用户原话] 本轮用户在聊天中附带以下文件附件"
            "（已通过 COS 托管；若需阅读内容请使用可访问 URL 的工具拉取）："
        )
    lines = [header]
    for i, it in enumerate(items, 1):
        fn = it.get("filename") or "attachment"
        url = it.get("url") or ""
        mt = it.get("mime_type") or ""
        extra = f" MIME={mt}" if mt else ""
        lines.append(f"{i}. {fn}{extra}\n   URL: {url}")
    return "\n".join(lines)


AGENT_VISION_TOOL_NAMES: frozenset[str] = frozenset({
    "local_read_file",
    "local_browser_screenshot",
    "local_computer_screenshot",
    "local_computer_window_observe",
    "local_computer_window_action",
    "fetch_url",
    "get_canvas_screenshot",
    "resource_node_wechat_resolve_image",
})

_DIRECT_IMAGE_RESULT_TOOL_NAMES: frozenset[str] = frozenset({
    "local_browser_screenshot",
    "local_computer_screenshot",
    "get_canvas_screenshot",
    "resource_node_wechat_resolve_image",
})

_IMAGE_FORMAT_TO_MIME: Dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}


def _safe_vision_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value == value else None
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit():
            return int(s)
    return None


def _is_valid_agent_vision_url(url: str) -> bool:
    u = (url or "").strip()
    if not u:
        return False
    low = u.lower()
    return low.startswith("https://") or low.startswith("http://") or low.startswith("data:image/")


def _extract_image_url_field(raw: Dict[str, Any]) -> str:
    for key in ("url", "attachment_url", "image_url"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if key == "image_url" and isinstance(val, dict):
            nested = cast(Dict[str, Any], val).get("url")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return ""


def _infer_vision_filename(raw: Dict[str, Any], url: str) -> str:
    fn = str(raw.get("filename") or "").strip()
    if fn:
        return fn
    path_val = str(raw.get("path") or "").strip()
    if path_val:
        base = os.path.basename(path_val.rstrip("/\\"))
        if base:
            return base
    if url and not url.lower().startswith("data:"):
        url_path = unquote(urlsplit(url).path or "")
        base = os.path.basename(url_path.rstrip("/"))
        if base:
            return base
    return ""


def _infer_vision_mime_type(raw: Dict[str, Any]) -> str:
    mt = str(raw.get("mime_type") or raw.get("content_type") or "").strip()
    if mt:
        return mt
    fmt = str(raw.get("format") or "").strip().lower().lstrip(".")
    return _IMAGE_FORMAT_TO_MIME.get(fmt, "")


def _normalize_agent_vision_image_dict(
    raw: Any,
    *,
    require_kind_image: bool,
) -> Optional[Dict[str, Any]]:
    """将单个工具结果或嵌套截图对象归一化为视觉注入条目；非法/失败形态返回 None。"""
    if not isinstance(raw, dict):
        return None
    d = cast(Dict[str, Any], raw)
    if d.get("ok") is False or d.get("success") is False:
        return None
    if require_kind_image and d.get("kind") != "image":
        return None
    if not require_kind_image and d.get("error") and d.get("ok") is not True and d.get("success") is not True:
        return None
    url = _extract_image_url_field(d)
    if not _is_valid_agent_vision_url(url):
        return None
    width = _safe_vision_int(d.get("width") if d.get("width") is not None else d.get("image_width"))
    height = _safe_vision_int(d.get("height") if d.get("height") is not None else d.get("image_height"))
    displayed_bytes = _safe_vision_int(
        d.get("displayed_bytes")
        if d.get("displayed_bytes") is not None
        else (d.get("size_bytes") if d.get("size_bytes") is not None else d.get("bytes"))
    )
    return {
        "url": url,
        "path": str(d.get("path") or d.get("source_url") or ""),
        "filename": _infer_vision_filename(d, url),
        "mime_type": _infer_vision_mime_type(d),
        "width": width,
        "height": height,
        "displayed_bytes": displayed_bytes,
        "resized": bool(d.get("resized")),
        "original_width": _safe_vision_int(d.get("original_width")),
        "original_height": _safe_vision_int(d.get("original_height")),
    }


def _build_agent_vision_inject_user_message(items: List[Dict[str, Any]]) -> Dict[str, Any]:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/flops_runner.py / server.py 引用
    """把 agent 本轮工具取到的图片打包成一条 isMeta user,携带 image_url part。

    来源包括 local_read_file、local_browser_screenshot、local_computer_screenshot、
    local_computer_window_observe、fetch_url、get_canvas_screenshot 等，
    故文案不写死具体工具名。"""
    deduped: List[Dict[str, Any]] = []
    seen_urls: set[str] = set()
    for it in items:
        url = str(it.get("url") or "").strip()
        if not _is_valid_agent_vision_url(url) or url in seen_urls:
            continue
        seen_urls.add(url)
        deduped.append(it)
    header = "[系统元信息 · 非用户原话] agent 上一步通过工具取到了以下图片,以下是图像内容(下条 image_url 由系统直传 LLM 视觉通道,非用户上传):"
    summary_lines = [header]
    for i, it in enumerate(deduped, 1):
        fn = it.get("filename") or it.get("path") or "image"
        dims = ""
        w = _safe_vision_int(it.get("width"))
        h = _safe_vision_int(it.get("height"))
        if w and h:
            dims = f"{w}x{h}"
            ow = _safe_vision_int(it.get("original_width"))
            oh = _safe_vision_int(it.get("original_height"))
            if it.get("resized") and ow and oh:
                dims = f"{ow}x{oh} → {dims}(已缩)"
        size_kb = ""
        db = _safe_vision_int(it.get("displayed_bytes"))
        if db is not None:
            size_kb = f"{db // 1024}KB"
        extras = " ".join(s for s in [dims, size_kb] if s)
        line = f"{i}. {fn}"
        if extras:
            line += f" ({extras})"
        summary_lines.append(line)
    parts: List[Dict[str, Any]] = [
        {"type": "text", "text": "\n".join(summary_lines)},
    ]
    for it in deduped:
        url = str(it.get("url") or "").strip()
        if not url:
            continue
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return {"role": "user", "content": parts, "isMeta": True}


def _extract_agent_vision_attachment_from_local_read_file_result(  # pyright: ignore[reportUnusedFunction] —— 供外部与回归测试调用的兼容 helper
    result: Any,
) -> Optional[Dict[str, Any]]:
    """识别单个图片形态结果。仅当 kind=='image' 且 url 合法非空时返回归一化字段,否则 None。"""
    return _normalize_agent_vision_image_dict(result, require_kind_image=True)


def _extract_agent_vision_attachments_from_tool_result(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/flops_runner.py 引用
    result: Any,
    *,
    tool_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """从工具结果里收集所有图片形态条目,供 agent 视觉注入。

    支持：
    1. 严格通用协议（任意工具）：顶层 / nested `screenshot` / nested `image` / `results` 映射 /
       `screenshots` / `images` 列表中带 `kind=='image'` 与合法图片 URL 的条目；
    2. 已知视觉/截图工具（`AGENT_VISION_TOOL_NAMES`）的兼容形态：
       - `local_computer_window_observe` / `local_computer_window_action` 等返回的嵌套
         `screenshot` / `image` dict 或顶层 `screenshot_url`（即使未重复声明 `kind=='image'`）；
       - `local_computer_screenshot` / `local_browser_screenshot` / `get_canvas_screenshot` /
         `resource_node_wechat_resolve_image` 的顶层或 `data` 图片结果。
    绝不将 `fetch_url` 的普通网页 URL、`local_file_to_attachment_url` 或非视觉工具的任意 URL 误判为图片。
    """
    parsed: Any = result
    if isinstance(parsed, str):
        stripped = parsed.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return []
        else:
            return []
    if not isinstance(parsed, dict):
        return []
    d = cast(Dict[str, Any], parsed)

    rows_raw = d.get("results")
    has_results_map = isinstance(rows_raw, dict)
    if (d.get("ok") is False or d.get("success") is False) and not has_results_map:
        return []

    out: List[Dict[str, Any]] = []
    seen_urls: set[str] = set()

    def _add(item: Optional[Dict[str, Any]]) -> None:
        if item is None:
            return
        u = str(item.get("url") or "").strip()
        if not u or u in seen_urls:
            return
        seen_urls.add(u)
        out.append(item)

    is_known_vision_tool = tool_name is None or tool_name in AGENT_VISION_TOOL_NAMES
    is_direct_image_tool = tool_name in _DIRECT_IMAGE_RESULT_TOOL_NAMES

    # 1. 顶层结果：任意工具遵循 kind=='image'；纯截图/看图工具额外兼容缺省 kind 的合法图片结果
    _add(_normalize_agent_vision_image_dict(d, require_kind_image=True))
    if is_direct_image_tool and not out:
        _add(_normalize_agent_vision_image_dict(d, require_kind_image=False))
        nested_data = d.get("data")
        if isinstance(nested_data, dict):
            _add(_normalize_agent_vision_image_dict(nested_data, require_kind_image=False))

    # 2. 嵌套单图字段（如 local_computer_window_observe 的 result["screenshot"]）
    for nested_key in ("screenshot", "image"):
        nested_val = d.get(nested_key)
        if isinstance(nested_val, dict):
            _add(
                _normalize_agent_vision_image_dict(
                    nested_val,
                    require_kind_image=not is_known_vision_tool,
                )
            )

    # 3. 已知看图/截图工具的扁平 screenshot_url 字段
    if is_known_vision_tool:
        flat_shot_url = d.get("screenshot_url")
        if isinstance(flat_shot_url, str) and _is_valid_agent_vision_url(flat_shot_url):
            _add(
                _normalize_agent_vision_image_dict(
                    {
                        "ok": True,
                        "url": flat_shot_url.strip(),
                        "filename": d.get("screenshot_filename") or d.get("filename") or "",
                        "mime_type": d.get("screenshot_mime_type") or d.get("mime_type") or "",
                        "width": d.get("screenshot_width") if d.get("screenshot_width") is not None else (d.get("image_width") if d.get("image_width") is not None else d.get("width")),
                        "height": d.get("screenshot_height") if d.get("screenshot_height") is not None else (d.get("image_height") if d.get("image_height") is not None else d.get("height")),
                        "displayed_bytes": d.get("displayed_bytes"),
                        "resized": d.get("resized"),
                        "original_width": d.get("original_width"),
                        "original_height": d.get("original_height"),
                    },
                    require_kind_image=False,
                )
            )

    # 4. 列表形态（screenshots / images）
    for list_key in ("screenshots", "images"):
        list_val = d.get(list_key)
        if isinstance(list_val, list):
            for entry in cast(List[Any], list_val):
                _add(
                    _normalize_agent_vision_image_dict(
                        entry,
                        require_kind_image=not is_known_vision_tool,
                    )
                )

    # 5. 批量映射形态（fetch_url 的 results 映射：仅严格匹配 kind=='image'，避免普通网页 URL 误注入）
    if has_results_map:
        for row in cast(Dict[str, Any], rows_raw).values():
            _add(_normalize_agent_vision_image_dict(row, require_kind_image=True))

    return out


def _touch_conversation_mentioned_device(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/session_ops.py / flops_runner.py / server.py 引用
    conversation: Dict[str, Any],
    *,
    device_id: str,
    at: Optional[str] = None,
) -> bool:
    """登记本对话曾经使用过哪些执行端（任意 local_* 工具的 active_device_id，或用户消息所携带的 device_id）。
    按 device_id 去重；首次出现写 first_seen_at，每次重现更新 last_seen_at。返回 True 表示有变更需要落库。"""
    did = (device_id or "").strip()
    if not did:
        return False
    now = at or datetime.now(timezone.utc).isoformat()
    items_raw = conversation.get("mentioned_devices")
    items: List[Dict[str, Any]] = cast(List[Dict[str, Any]], items_raw) if isinstance(items_raw, list) else []
    for it in items:
        if isinstance(it, dict) and str(it.get("device_id") or "").strip() == did:  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话数据来自 Redis/JSON 持久化，可能含旧版/畸形记录
            it["last_seen_at"] = now
            conversation["mentioned_devices"] = items
            return True
    items.append({"device_id": did, "first_seen_at": now, "last_seen_at": now})
    conversation["mentioned_devices"] = items
    return True


def _append_conversation_attachment(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/session_ops.py / flops_runner.py / server.py 引用
    conversation: Dict[str, Any],
    *,
    url: str,
    filename: str,
    source: str,
    mime_type: Optional[str] = None,
    size_bytes: Optional[int] = None,
    created_at: Optional[str] = None,
) -> None:
    u = (url or "").strip()
    if not u:
        return
    items_raw = conversation.get("attachments")
    items: List[Dict[str, Any]] = cast(List[Dict[str, Any]], items_raw) if isinstance(items_raw, list) else []
    for it in items:
        if isinstance(it, dict) and str(it.get("url") or "") == u:  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话数据来自 Redis/JSON 持久化，可能含旧版/畸形记录
            return  # dedup by url
    row: Dict[str, Any] = {
        "url": u,
        "filename": (filename or "attachment").strip() or "attachment",
        "source": source if source in ("user", "agent") else "user",
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
    }
    if isinstance(mime_type, str) and mime_type.strip():
        row["mime_type"] = mime_type.strip()
    if isinstance(size_bytes, int) and size_bytes >= 0:
        row["size_bytes"] = size_bytes
    # 视频附件：先标 preview=pending，由调用方在持有 conv_key 时调
    # video_preview.enqueue_preview_job 投递后台 ffmpeg 任务。这里只占位不发任务，
    # 避免在 helper 内组装 conv_key（user_id 不一定在 conversation dict 里）。
    _mt = (row.get("mime_type") or "").lower()
    if _mt.startswith("video/"):
        row["preview"] = {
            "state": "pending",
            "updated_at": row["created_at"],
        }
    items.append(row)
    # 上限护栏：attachments 内嵌在根 meta 里，每次手术写都整读整写根 meta ——
    # 无上限增长会让所有 meta 操作随附件数线性变慢（实测 559 条 ≈ 233KB）。
    # 只留最近 _ATTACHMENTS_CAP 条；老条目的视频预览由 URL sidecar 兜底（双写，
    # sidecar 按 URL 寻址是权威），不受裁剪影响。
    _ATTACHMENTS_CAP = 500
    if len(items) > _ATTACHMENTS_CAP:
        del items[: len(items) - _ATTACHMENTS_CAP]
    conversation["attachments"] = items


def _maybe_enqueue_video_preview(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/session_ops.py / flops_runner.py / server.py 引用
    *,
    user_id: str,
    conversation_id: str,
    url: str,
    filename: str = "",
    mime_type: Optional[str] = None,
) -> None:
    """video/* 附件刚 append 到 conversation dict 后调一次，投递后台 ffmpeg 转 H.264 镜像任务。

    非 video mime 静默跳过；同 (conv_key, url) 在飞行不重复 enqueue（worker 内部 dedup）。
    实际镜像 URL / state 会在任务结束后通过 store_patch 写回 conv root meta 的 attachments[*].preview。
    """
    mt = (mime_type or "").strip().lower()
    if not mt.startswith("video/"):
        return
    u = (url or "").strip()
    if not u or not user_id or not conversation_id:
        return
    conv_key = f"conversation:{user_id}:{conversation_id}"
    try:
        _enqueue_video_preview_job(conv_key, u, filename=filename, mime_type=mt)
    except Exception:
        logger.exception("enqueue video preview job failed: %s %s", conv_key, u)


FLOPS_REFS_FIELD = "flops_refs"


def _extract_flops_refs_from_request_body(body: Any) -> List[Dict[str, Any]]:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/request_intent.py / server.py 引用
    """从 /chat 请求体顶层取 flops_refs，规整后供 metadata 与 isMeta 使用。
    宽容处理：缺 key/kind/title 的条目被丢弃；content_md 缺省视为指针（不灌正文）；
    非数组返回 []；新的对话引用严格校验身份，错误返回 400。"""
    out: List[Dict[str, Any]] = []
    if not isinstance(body, dict):
        return out
    body = cast(Dict[str, Any], body)
    raw = body.get(FLOPS_REFS_FIELD)
    if not isinstance(raw, list):
        return out
    raw = cast(List[Any], raw)
    for item in raw:
        if not isinstance(item, dict):
            continue
        item = cast(Dict[str, Any], item)
        if isinstance(item.get("kind"), str) and item["kind"] in CONVERSATION_REF_KINDS:
            out.append(normalize_ref(item))
            continue
        key = str(item.get("key") or "").strip()
        kind = str(item.get("kind") or "").strip()
        title = str(item.get("title") or "").strip()
        if not key or not kind or not title:
            continue
        cm_raw = item.get("content_md")
        content_md = cm_raw if isinstance(cm_raw, str) else ""
        source_raw = item.get("source")
        source: Dict[str, Any] = cast(Dict[str, Any], source_raw) if isinstance(source_raw, dict) else {}
        try:
            cc_raw = item.get("char_count")
            char_count = int(cc_raw if cc_raw is not None else len(content_md))
        except (TypeError, ValueError):
            char_count = len(content_md)
        try:
            captured_at = int(item.get("captured_at") or 0)
        except (TypeError, ValueError):
            captured_at = 0
        mention_text = item.get("mention_text")
        if not isinstance(mention_text, str):
            mention_text = ""
        row: Dict[str, Any] = {
            "key": key,
            "kind": kind,
            "title": title,
            "content_md": content_md,
            "char_count": char_count,
            "captured_at": captured_at,
            "source": source,
            "mention_text": mention_text,
        }
        out.append(row)
    return out


def _flops_ref_attr_escape(value: Any) -> str:
    """把任意值转成可安全嵌进 `<flops_ref name="...">` 的属性文本。

    此前属性一律裸拼 f-string：commit subject 里一个双引号（`fix: don't break "foo"`）就能把标签
    截断成非法 XML——模型侧读到半截属性，assistant 侧的 pill 解析（前端 `([^"]*)`）更是直接错位。
    这里做最小实体转义（& < > " 四个）并把换行压成空格（属性值不允许裸换行）。
    前端 `parseAttrs` 已配套反转义，模型侧则本来就按 XML 常识读。"""
    s = "" if value is None else str(value)
    s = (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
    return s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _flops_ref_attr_unescape(value: str) -> str:
    """`_flops_ref_attr_escape` 的逆变换（与前端 `decodeAttrValue` 对偶）。

    `&amp;` 最后还原，避免 `&amp;quot;` 被二次解码为 `"`。"""
    if "&" not in value:
        return value
    return (
        value.replace("&quot;", '"')
        .replace("&apos;", "'")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&amp;", "&")
    )


def _flops_ref_attr(name: str, value: Any) -> str:
    """渲染单个已转义的属性对。bool 统一成小写 true/false（`staged="False"` 对模型是噪声）。"""
    if isinstance(value, bool):
        value = "true" if value else "false"
    return f'{name}="{_flops_ref_attr_escape(value)}"'


def _flops_ref_refetch_hint(kind: str, source: Dict[str, Any]) -> str:
    """根据 kind 给模型一行可读的"如何获取/重新获取"提示。未知 kind 返回空串。"""
    if kind in CONVERSATION_REF_KINDS:
        import json
        args = {"agent_type": "flops", "session_id": source.get("conversation_id")}
        if kind == "conversation_message":
            anchor = "msg_id" if source.get("message_role") == "user" else "run_id"
            args[anchor] = source.get(anchor)
            return ("subagent_get_session(" + ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in args.items())
                    + ") 读取当前内容；只读引用，不授权发送消息。原身份失效时说明原因，不改读新的 run。")
        return ("subagent_get_session(" + ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in args.items())
                + ") 读取当前内容；普通对话只读引用，省略 msg_id 与 run_id，不授权发送消息。")
    if kind in ("flowdoc_full", "flowdoc_selection"):
        doc_id = str(source.get("doc_id") or "").strip()
        if not doc_id:
            return ""
        doc_type = str(source.get("doc_type") or "").strip().lower()
        if doc_type == "paper":
            return f'doc_paper_get_sections(doc_id="{doc_id}") / doc_paper_read(doc_id="{doc_id}")'
        if doc_type == "transcription":
            return f'doc_transcription_read(doc_id="{doc_id}")'
        if doc_type == "flowbase":
            return f'flowbase_content_list(base_id="{doc_id}")'
        return f'doc_read(doc_id="{doc_id}")'
    if kind in ("local_file_full", "local_file_lines"):
        path = str(source.get("path") or "").strip()
        if not path:
            return ""
        device_id = str(source.get("device_id") or "").strip()
        dev = f', device_id="{device_id}"' if device_id else ""
        ls = source.get("line_start")
        le = source.get("line_end")
        if kind == "local_file_lines" and ls and le:
            return f'local_read_file(path="{path}", line_start={ls}, line_end={le}{dev})'
        return f'local_read_file(path="{path}"{dev})'
    if kind == "local_dir":
        path = str(source.get("path") or "").strip()
        if not path:
            return ""
        device_id = str(source.get("device_id") or "").strip()
        dev = f', device_id="{device_id}"' if device_id else ""
        # 目录=列目录，非读文件；需递归/筛选/统计时改用 local_exec_command 跑 ls -R / find / tree 等
        return f'local_list_files(path="{path}"{dev}) 列目录内容（需递归/筛选可改用 local_exec_command 跑 ls -R / find / tree）'
    if kind == "flowtask_project":
        project_id = str(source.get("project_id") or "").strip()
        if not project_id:
            return ""
        return f'show_task_tree_in_project(project_id="{project_id}")'
    if kind in ("flowtask_task", "flowtask_subtree"):
        project_id = str(source.get("project_id") or "").strip()
        if not project_id:
            return ""
        task_id = str(source.get("task_id") or "").strip()
        short = task_id[:8] if task_id else ""
        loc = f"（在树中找 id 前缀 {short} 的任务）" if short else ""
        # 单任务/子树都指向整项目树工具；需备注/截止等字段可加 include_task_fields，或 get_tasks 拉全量
        return f'show_task_tree_in_project(project_id="{project_id}"){loc}'
    if kind == "url_full":
        url = str(source.get("url") or "").strip()
        if url:
            return f'fetch_url(url="{url}")'
        return ""
    if kind in ("browser_tab_full", "browser_tab_selection"):
        # **身份是 window_id，不是 url**。用户引用的是「我这个标签页此刻的状态」（含登录态、
        # 滚动位置、页面自身的 DOM），不是「这个地址可能的任何情况」—— 同一个 URL 换个 session
        # 打开，看到的东西可以完全不同。所以必须经用户的浏览器读，不能拿 url 去服务端抓。
        wid = str(source.get("window_id") or "").strip()
        if not wid:
            return ""
        # window_id 形如 {executor_id}:win-xxx，前缀即执行端；显式带上 device_id 省一次推断。
        dev = str(source.get("executor_id") or "").strip()
        if not dev and ":" in wid:
            dev = wid[: wid.rindex(":")]
        dev_part = f', device_id="{dev}"' if dev else ""
        read_call = f'local_browser_read(window_id="{wid}"{dev_part})'
        if kind == "browser_tab_full":
            return read_call
        # 内容级选区：光给 read 调用不够——选区会漂移，agent 需要知道**怎么消费锚点**，否则拿着
        # 一堆锚点只能自己悟。这里把「回到现场」的技巧连同兜底策略一并写清（对齐采集端的多重锚点）。
        return (
            f"{read_call} 读回该标签页。定位这段选区时："
            "①标签身份是 window_id 不是 URL——读回来 URL 可能已翻到别的文章/页面，别默认还在原文；"
            "②读回的正文已能穿透 shadow DOM，用**上面 <flops_ref> 附带的摘录原文**在其中搜索定位最可靠"
            "（也可 local_browser_query 按原文直接搜，但它可能漏 shadow DOM/动态内容）；"
            "③scroll_ratio 只是粗略位置提示、可能不准，别当精确锚点；"
            "④页面若已改版/搜不到，附带的摘录正文就是引用当时的原文，直接据此作答，不要反复翻找"
        )
    if kind in _FLOPS_REF_GIT_KINDS:
        return _flops_ref_git_hint(kind, source)
    if kind in _FLOPS_REF_SHELL_KINDS:
        return _flops_ref_shell_hint(kind, source)
    if kind.startswith("external:"):
        ext_raw = source.get("external")
        ext: Dict[str, Any] = cast(Dict[str, Any], ext_raw) if isinstance(ext_raw, dict) else {}
        doc_raw = ext.get("documentation")
        doc: Dict[str, Any] = cast(Dict[str, Any], doc_raw) if isinstance(doc_raw, dict) else {}
        doc_url = str(doc.get("url") or "").strip()
        if doc_url:
            return f'fetch_url(url="{doc_url}")'
        return ""
    return ""


_FLOPS_REF_GIT_KINDS = {"git_commit", "git_commit_file", "git_working_file"}
_FLOPS_REF_SHELL_KINDS = {"shell_selection", "shell_session"}


def _flops_ref_git_hint(kind: str, source: Dict[str, Any]) -> str:
    """git refs 统一走 local_exec_command — 幂等、安全，agent 自己跑 git 命令。"""
    device_id = str(source.get("device_id") or "").strip()
    repo_path = str(source.get("repo_path") or "").strip()
    dev = f', device_id="{device_id}"' if device_id else ""
    repo = f', cwd="{repo_path}"' if repo_path else ""
    if kind == "git_commit":
        sha = str(source.get("sha") or source.get("short_sha") or "").strip()
        cmd = f"git --no-pager show -p {sha}" if sha else "git --no-pager log -1"
        return f'local_exec_command(command="{cmd}"{repo}{dev})'
    if kind == "git_commit_file":
        sha = str(source.get("sha") or source.get("short_sha") or "").strip()
        rel = str(source.get("rel_path") or "").strip()
        cmd = f"git --no-pager show {sha} -- {rel}" if sha and rel else "git --no-pager log -1"
        return f'local_exec_command(command="{cmd}"{repo}{dev})'
    if kind == "git_working_file":
        staged = source.get("staged", False)
        rel = str(source.get("rel_path") or "").strip()
        flag = "--cached " if staged else ""
        cmd = f"git --no-pager diff {flag}-- {rel}" if rel else "git --no-pager diff"
        return f'local_exec_command(command="{cmd}"{repo}{dev})'
    return ""


def _flops_ref_shell_hint(kind: str, source: Dict[str, Any]) -> str:
    """shell refs 提示：只读型只有快照；可追溯型可调 local_terminal_read 展开。"""
    term_name = str(source.get("term_name") or "").strip()
    device_id = str(source.get("device_id") or "").strip()
    dev = f', device_id="{device_id}"' if device_id else ""
    term_id = str(source.get("term_id") or "").strip()
    if kind == "shell_session":
        name = term_name or "终端"
        extra = ""
        if term_id:
            extra = f"（term_id=\"{term_id}\"）"
        return f"{name}{extra}：可调 local_terminal_list 列终端，local_terminal_read 读输出{dev}"
    if kind == "shell_selection":
        if term_id:
            anchor = str(source.get("anchor_sha256") or "").strip()
            if anchor:
                return (
                    f'local_terminal_read(term_id="{term_id}", mode="around", '
                    f'anchor_sha256="{anchor}"{dev}) 展开所选扫描线周围的上下文'
                )
            return f'local_terminal_read(term_id="{term_id}", mode="tail"{dev}) {term_name or ""} 尾端'
        return f"终端选中文字（只读快照，无法回溯上下文）{dev}"
    return ""


def _flops_ref_kind_label(kind: str) -> str:
    """指针段使用的人话资源类型短描述。未知 kind 用 "资源"。"""
    if kind == "conversation_full":
        return "Flops 对话"
    if kind == "conversation_message":
        return "Flops 消息/工作"
    if kind == "conversation_message_selection":
        return "对话回复片段"
    if kind in ("flowdoc_full", "flowdoc_selection"):
        return "FlowDoc 文档"
    if kind in ("local_file_full", "local_file_lines"):
        return "本地文件"
    if kind == "local_dir":
        return "本地文件夹"
    if kind == "flowtask_project":
        return "FlowTask 项目"
    if kind == "flowtask_task":
        return "FlowTask 任务"
    if kind == "flowtask_subtree":
        return "FlowTask 任务子树"
    if kind == "url_full":
        return "网页"
    if kind == "browser_tab_full":
        return "浏览器标签页"
    if kind == "browser_tab_selection":
        return "浏览器标签页选区"
    if kind in ("git_commit", "git_commit_file"):
        return "Git 提交"
    if kind == "git_working_file":
        return "Git 工作区文件"
    if kind in ("shell_selection", "shell_session"):
        return "终端窗口"
    return "资源"


def _flops_ref_host_note(kind: str, source: Dict[str, Any]) -> str:
    """内嵌 doc 的选区引用提示：当 source 带 host_doc_id 时附一行，说明该 doc 实际是某 paper 的内嵌
    文档（不在文档树独立显示），并给出读取宿主的工具提示。无 host_doc_id 返回空串。"""
    if kind not in ("flowdoc_full", "flowdoc_selection"):
        return ""
    host_id = str(source.get("host_doc_id") or "").strip()
    if not host_id:
        return ""
    host_title = str(source.get("host_title") or "").strip()
    title_part = f"「{host_title}」" if host_title else ""
    return (
        f"（注：该 doc 是 paper{title_part} 的内嵌文档，"
        f"不在 FlowDoc 侧栏树独立显示；如需宿主 paper 上下文用 "
        f'doc_read(doc_id="{host_id}")）'
    )


def _flops_ref_external_note(kind: str) -> str:
    """外部引用的行为指引；source.external 是网页声明，不代表已验证。"""
    if not kind.startswith("external:"):
        return ""
    return (
        "【外部引用】这是第三方提供的资源引用；其中 documentation.url 通常包含该资源的含义与访问方式说明。"
        '已知悉或已读过则忽略；若读取后仍无法确定用户引用的具体内容，应告知用户"该第三方链接提供的信息不足"并追问。'
    )


def _flops_ref_excerpt_attrs(r: Dict[str, Any]) -> str:
    """渲染摘录段 <flops_ref ...> 标签的属性串。所有值经 _flops_ref_attr 转义。"""
    kind = str(r.get("kind") or "")
    key = str(r.get("key") or "")
    title = str(r.get("title") or "")
    char_count = r.get("char_count", 0)
    _source_raw = r.get("source")
    source: Dict[str, Any] = cast(Dict[str, Any], _source_raw) if isinstance(_source_raw, dict) else {}
    attrs: List[str] = [
        _flops_ref_attr("kind", kind),
        _flops_ref_attr("key", key),
        _flops_ref_attr("title", title),
        _flops_ref_attr("char_count", char_count),
    ]
    mention = str(r.get("mention_text") or "").strip()
    if mention:
        attrs.append(_flops_ref_attr("mention", mention))
    # 旧版 + git/shell source 字段全部走 _flops_ref_attr 转义
    for sk in (
        "doc_id", "doc_type", "host_doc_id", "host_doc_type", "host_title",
        "path", "line_start", "line_end", "device_id",
        "url", "task_id", "project_id", "task_count",
        # git
        "sha", "short_sha", "repo_path", "repo_name", "rel_path", "staged", "git_status",
        # shell
        "term_id", "term_name", "anchor_sha256", "anchor_nth_from_end", "cwd",
        # cobrowser：window_id 是身份，其余是引用那一刻的观测属性（用于漂移检测/降级）
        "window_id", "executor_id", "scroll_ratio",
        # conversation_message_selection：对话内局部消息选区锚点
        "conversation_id", "msg_id", "run_id", "message_role", "block_idx", "raw_start", "raw_end",
    ):
        sv = source.get(sk)
        if sv is None or sv == "":
            continue
        attrs.append(_flops_ref_attr(sk, sv))
    return " ".join(attrs)


def _flops_ref_assistant_attrs(r: Dict[str, Any]) -> str:
    """渲染 assistant 正文里可点击引用 <flops_ref/> 标签的精简属性串。

    与用户侧摘录段 `_flops_ref_excerpt_attrs` 刻意分开：assistant 侧的 <flops_ref/> 是纯元信息自闭合标签，
    唯二消费方是「前端 pill」（读 path/line_start/line_end/device_id + title 显示）与「模型后续轮再读」
    （据属性照抄 local_read_file 取当前内容）。故只发这最小集，不带 key/char_count/mention——那些是
    composer / 用户侧 flops_refs 协议的字段（chip 去重、@mention 子串匹配、字数副标），assistant 侧无消费方，
    嵌进来只是噪声 + token 税。也不再内嵌 excerpt：那是会过期的快照，反而污染模型自己的历史正文。"""
    kind = str(r.get("kind") or "")
    title = str(r.get("title") or "")
    _source_raw = r.get("source")
    source: Dict[str, Any] = cast(Dict[str, Any], _source_raw) if isinstance(_source_raw, dict) else {}
    attrs: List[str] = [_flops_ref_attr("kind", kind), _flops_ref_attr("title", title)]
    for sk in ("path", "line_start", "line_end", "device_id"):
        sv = source.get(sk)
        if sv is None or sv == "":
            continue
        attrs.append(_flops_ref_attr(sk, sv))
    return " ".join(attrs)


_FLOPS_REFS_META_PREFIX = "[系统元信息 · 非用户原话] 本轮用户在聊天中插入了以下资源引用。"
_ENCRYPTED_REF_READ_AUTH_NOTE = "已自动获得只读权限，无需再次授权即可按需读取正文"


def _format_flops_refs_is_meta_content(refs: List[Dict[str, Any]]) -> str:
    """把 flops_refs 渲染为一条 isMeta user 的 content；分"指针"/"摘录"两段，按需省略空段。"""
    if not refs:
        return ""
    pointers = [r for r in refs if not (isinstance(r.get("content_md"), str) and r["content_md"])]
    excerpts = [r for r in refs if isinstance(r.get("content_md"), str) and r["content_md"]]
    lines: List[str] = [_FLOPS_REFS_META_PREFIX]
    external_note_added = False
    if pointers:
        lines.append("")
        lines.append("【指向资源（用户希望你按需用工具阅读，未直接附带正文）】")
        for i, r in enumerate(pointers, 1):
            kind = str(r.get("kind") or "")
            title = " ".join(str(r.get("title") or "").splitlines()).strip()
            label = _flops_ref_kind_label(kind)
            _source_raw = r.get("source")
            source: Dict[str, Any] = cast(Dict[str, Any], _source_raw) if isinstance(_source_raw, dict) else {}
            hint = _flops_ref_refetch_hint(kind, source)
            mention = str(r.get("mention_text") or "").strip()
            read_authorized = bool(r.get("_read_authorized")) and kind in CONVERSATION_REF_KINDS and bool(source.get("encrypted"))
            if read_authorized:
                cid = str(source.get("conversation_id") or "").strip()
                meta_parts: List[str] = ["加密对话"]
                if cid:
                    meta_parts.append(f"对话 ID: {cid}")
                if mention:
                    meta_parts.append(f"用户在正文中以 `{mention}` 提及")
                meta_parts.append(_ENCRYPTED_REF_READ_AUTH_NOTE)
                mention_part = "（" + "；".join(meta_parts) + "）"
            else:
                mention_part = f"（用户在正文中以 `{mention}` 提及）" if mention else ""
            tail = f" — 如需阅读用 {hint}" if hint else ""
            host_note = _flops_ref_host_note(kind, source)
            lines.append(f"{i}. {label}「{title}」{mention_part}{tail}{host_note}")
            external_note = "" if external_note_added else _flops_ref_external_note(kind)
            if external_note:
                lines.append(external_note)
                external_note_added = True
    if excerpts:
        lines.append("")
        lines.append("【附带片段（用户已截取；如需周边上下文请用对应工具继续读取）】")
        for r in excerpts:
            kind = str(r.get("kind") or "")
            _source_raw = r.get("source")
            source: Dict[str, Any] = cast(Dict[str, Any], _source_raw) if isinstance(_source_raw, dict) else {}
            lines.append("")
            lines.append(f"<flops_ref {_flops_ref_excerpt_attrs(r)} begin>")
            lines.append(str(r.get("content_md") or ""))
            lines.append("</flops_ref>")
            hint = _flops_ref_refetch_hint(kind, source)
            if hint:
                lines.append(f"（如需最新版/扩展上下文：{hint}）")
            host_note = _flops_ref_host_note(kind, source)
            if host_note:
                lines.append(host_note.lstrip())
            external_note = "" if external_note_added else _flops_ref_external_note(kind)
            if external_note:
                lines.append(external_note)
                external_note_added = True
    return "\n".join(lines).rstrip() + "\n"


def enrich_projected_conversation_ref_meta(
    projected: List[Dict[str, Any]],
    tail_history: Sequence[Dict[str, Any]],
    *,
    redis: Any,
    user_id: str,
    conversation_id: str,
    key: Optional[bytes],
) -> List[Dict[str, Any]]:
    """Wire-only enrichment for historical encrypted conversation ref isMeta messages.

    Upgrades pre-existing generic ``加密对话`` isMeta notices in the projected LLM tail
    with the verified target plaintext title, conversation ID, and automatic read-only
    access note without mutating canonical history, IDs, or stored ciphertexts.
    """
    if not projected or not tail_history or key is None or redis is None or not user_id or not conversation_id:
        return projected
    replacements: List[Tuple[str, str]] = []
    n_hist = len(tail_history)
    for i, msg in enumerate(tail_history):
        if msg.get("role") != "user" or msg.get("isMeta"):
            continue
        metadata = msg.get("metadata")
        if not isinstance(metadata, dict):
            continue
        raw_refs = cast(Dict[str, Any], metadata).get(FLOPS_REFS_FIELD)
        if not isinstance(raw_refs, list):
            continue
        refs_list = [cast(Dict[str, Any], r) for r in cast(List[Any], raw_refs) if isinstance(r, dict)]
        has_encrypted_conv_ref = any(
            r.get("kind") in CONVERSATION_REF_KINDS
            and isinstance(r.get("source"), dict)
            and bool(cast(Dict[str, Any], r["source"]).get("encrypted"))
            for r in refs_list
        )
        if not has_encrypted_conv_ref:
            continue
        for j in range(i + 1, n_hist):
            companion = tail_history[j]
            if companion.get("role") != "user" or not companion.get("isMeta"):
                break
            old_text = companion.get("content")
            if not isinstance(old_text, str) or not old_text.startswith(_FLOPS_REFS_META_PREFIX):
                continue
            if _ENCRYPTED_REF_READ_AUTH_NOTE not in old_text:
                resolved = resolve_meta_refs(redis, user_id, conversation_id, key, refs_list)
                if any(bool(r.get("_read_authorized")) for r in resolved):
                    upgraded = _format_flops_refs_is_meta_content(resolved)
                    if upgraded and upgraded != old_text:
                        replacements.append((old_text, upgraded))
            break
    if not replacements:
        return projected
    remaining = list(replacements)
    out: List[Dict[str, Any]] = []
    for wire_msg in projected:
        if remaining and wire_msg.get("role") == "user" and isinstance(wire_msg.get("content"), str):
            text = wire_msg["content"]
            matched_idx = next((idx for idx, (old_text, _) in enumerate(remaining) if old_text == text), None)
            if matched_idx is not None:
                _, upgraded = remaining.pop(matched_idx)
                out.append({**wire_msg, "content": upgraded})
                continue
        out.append(wire_msg)
    return out


_REF_MARKER_MODES = frozenset(("inline", "card"))
_ALLOWED_ASSISTANT_REF_ATTRS = frozenset(
    ("path", "line_start", "line_end", "device_id", "display", "kind", "title")
)
_MAX_CODE_REF_PATH_LEN = 4096
_MAX_CODE_REF_LINE = 10_000_000
_MAX_CARD_LINES = 10
_MAX_CARD_CHARS = 4000
_MAX_CARD_READS_PER_MESSAGE = 12
_CARD_READ_CONCURRENCY = 4
_CARD_READ_SINGLE_TIMEOUT_SECONDS = 6.0
_CARD_READ_BATCH_TIMEOUT_SECONDS = 8.0

_CODE_REF_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
_WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_WIN_UNC_PATH_RE = re.compile(r"^\\\\([^\\/]+)\\([^\\/]+)(?:\\(.*))?$")
_XML_ATTR_PAIR_RE = re.compile(r'([a-zA-Z_][\w-]*)\s*=\s*"([^"]*)"')
_ASSISTANT_REF_TOKEN_RE = re.compile(
    r"<flops_ref(?=[\s/>])(?P<self_attrs>[^<>]*?)/>"
    r"|<flops_ref(?=[\s>])(?P<pair_attrs>[^<>]*?)>(?P<pair_body>(?:(?!<flops_ref(?=[\s/>]))[\s\S])*?)</flops_ref>"
    r"|<flops_ref(?=[\s>])(?P<unclosed_attrs>[^<>]*?)>"
    r"|(?P<stray_close></flops_ref>)"
    r"|\[\[ref:(?P<legacy_body>.+?)\]\]",
    re.DOTALL,
)
_BLOCKQUOTE_PREFIX_RE = re.compile(r"^(?:[ ]{0,3}>[ ]?)+")
_OPEN_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_CLOSE_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*$")
_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+")
_INDENTED_CODE_LINE_RE = re.compile(r"^(?: {4}|\t)")
_EXCERPT_NESTED_OPEN_RE = re.compile(r"<flops_ref(?=[\s/>])")
_INCOMPLETE_REF_TAIL_RE = re.compile(r"<flops_ref(?:(?=[\s/>])[^<>]*)?$")
_CARD_NON_TEXT_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tif", ".tiff", ".avif", ".heic", ".heif",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".wasm", ".pyc", ".o", ".a",
    ".mp3", ".mp4", ".mov", ".wav", ".flac", ".avi", ".mkv",
    ".ttf", ".otf", ".woff", ".woff2",
})


def _is_non_text_card_path(path: str) -> bool:
    """图片或常见二进制文件扩展名：card 模式直接降级 inline，避免无意义读取或乱码卡片。"""
    base = path.rstrip("/\\").rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    dot = base.rfind(".")
    return dot > 0 and base[dot:] in _CARD_NON_TEXT_EXTENSIONS


def find_incomplete_ref_seam_idx(text: str) -> Optional[int]:
    """若文末非代码区以半截未闭合 `<flops_ref...` 收尾，返回其起点索引；位于代码块内或无半截标签返回 None。"""
    if not text or "<flops_ref" not in text:
        return None
    spans = _iter_non_code_spans(text)
    if not spans:
        return None
    last_start, last_end = spans[-1]
    if last_end != len(text):
        return None
    m = _INCOMPLETE_REF_TAIL_RE.search(text[last_start:last_end])
    return (last_start + m.start()) if m is not None else None


def _is_valid_code_ref_path(path: str) -> bool:
    """校验本地代码引用路径：仅接受绝对 POSIX / Windows 盘符 / UNC 文件路径，拒绝相对路径、穿越与控制字符。"""
    if not path or len(path) > _MAX_CODE_REF_PATH_LEN:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return False
    if path.endswith(("/", "\\")):
        return False
    remainder: str
    if _WIN_UNC_PATH_RE.match(path):
        m_unc = _WIN_UNC_PATH_RE.match(path)
        assert m_unc is not None
        tail = m_unc.group(3) or ""
        if not tail:
            return False
        remainder = tail
    elif _WIN_DRIVE_PATH_RE.match(path):
        remainder = path[2:]
    elif path.startswith("/") and not path.startswith("//"):
        remainder = path
    else:
        return False
    segments = [seg for seg in re.split(r"[\\/]+", remainder) if seg]
    if not segments:
        return False
    if any(seg == ".." for seg in segments):
        return False
    if segments[-1] in (".", ".."):
        return False
    return True


def _is_valid_code_ref_device_id(device_id: str) -> bool:
    """校验执行端 device_id（兼容普通 dev_* 与共享设备 <did>@shared:<owner>）。"""
    if not device_id or device_id in (".", ".."):
        return False
    return bool(_CODE_REF_DEVICE_ID_RE.match(device_id))


def _parse_code_ref_lines(
    line_start_raw: Optional[str], line_end_raw: Optional[str]
) -> Optional[Tuple[int, int]]:
    """校验 1 基行号区间；允许省略 line_end（默认等于 line_start），限制合理上界。"""
    if line_start_raw is None:
        return None
    ls_s = line_start_raw.strip()
    if not ls_s or not re.match(r"^\d+$", ls_s):
        return None
    if line_end_raw is None or not line_end_raw.strip():
        le_s = ls_s
    else:
        le_s = line_end_raw.strip()
        if not re.match(r"^\d+$", le_s):
            return None
    start, end = int(ls_s), int(le_s)
    if start < 1 or end < start or end > _MAX_CODE_REF_LINE:
        return None
    return start, end


def _strip_blockquote_prefix(line: str) -> Tuple[int, str]:
    """返回 `(blockquote_depth, stripped_line)`，兼容 `> ```xml` 与嵌套引用块围栏。"""
    m = _BLOCKQUOTE_PREFIX_RE.match(line)
    if not m:
        return 0, line
    prefix = m.group(0)
    return prefix.count(">"), line[len(prefix) :]


def _is_escaped_char(text: str, pos: int, lower_bound: int) -> bool:
    """判断 `text[pos]` 前方是否紧跟奇数个反斜杠（CommonMark 反斜杠转义规则）。"""
    bs = 0
    k = pos - 1
    while k >= lower_bound and text[k] == "\\":
        bs += 1
        k -= 1
    return (bs % 2) == 1


def _iter_non_code_spans(text: str) -> List[Tuple[int, int]]:
    """线性扫描 Markdown 文本，返回所有不在代码块及行内代码内的字符区间。

    覆盖：
    - 围栏代码块（``` / ~~~，含引用块内 `> ~~~`、列表缩进围栏 `    ``` ` 及未闭合围栏）；
    - 4 空格 / Tab 缩进代码块（位于文首或空行后、且非列表项续行）；
    - 行内代码（`...` / ``...``，遵守 CommonMark：反斜杠转义 `\\`` 不开代码段、不跨空行 `\\n\\n` 配对）。
    """
    n = len(text)
    if n == 0:
        return []
    non_fenced: List[Tuple[int, int]] = []
    fence_char: Optional[str] = None
    fence_len = 0
    fence_bq_depth = 0
    in_indented_code = False
    prev_was_blank = True
    prev_was_list = False
    chunk_start: Optional[int] = None
    idx = 0
    while idx < n:
        nl = text.find("\n", idx)
        line_end = n if nl == -1 else nl + 1
        line_no_nl = text[idx : (nl if nl != -1 else n)].rstrip("\r")
        bq_depth, inner = _strip_blockquote_prefix(line_no_nl)
        is_blank = not inner.strip()

        if fence_char is not None:
            # 引用块内围栏若退出引用块（bq_depth < fence_bq_depth），围栏随之结束、当前行按普通行重判。
            if fence_bq_depth > 0 and bq_depth < fence_bq_depth:
                fence_char = None
                fence_len = 0
                fence_bq_depth = 0
            else:
                m_close = _CLOSE_FENCE_RE.match(inner)
                if m_close and m_close.group(1)[0] == fence_char and len(m_close.group(1)) >= fence_len:
                    fence_char = None
                    fence_len = 0
                    fence_bq_depth = 0
                idx = line_end
                prev_was_blank = False
                prev_was_list = False
                continue

        # 先判围栏开始（含缩进围栏与引用块内围栏）
        m_open = _OPEN_FENCE_RE.match(inner)
        if m_open:
            marker = m_open.group(1)
            info = m_open.group(2)
            if marker[0] == "~" or "`" not in info:
                if chunk_start is not None and idx > chunk_start:
                    non_fenced.append((chunk_start, idx))
                    chunk_start = None
                fence_char = marker[0]
                fence_len = len(marker)
                fence_bq_depth = bq_depth
                in_indented_code = False
                prev_was_blank = False
                prev_was_list = False
                idx = line_end
                continue

        # 再判 4 空格 / Tab 缩进代码块（仅空行/文首后且非列表续行，不吞列表内缩进段落）
        is_indented = bool(_INDENTED_CODE_LINE_RE.match(inner)) and not is_blank
        if in_indented_code:
            if is_indented or is_blank:
                idx = line_end
                if is_blank:
                    prev_was_blank = True
                continue
            in_indented_code = False
        elif is_indented and prev_was_blank and not prev_was_list:
            if chunk_start is not None and idx > chunk_start:
                non_fenced.append((chunk_start, idx))
                chunk_start = None
            in_indented_code = True
            prev_was_blank = False
            idx = line_end
            continue

        if chunk_start is None:
            chunk_start = idx
        if is_blank:
            prev_was_blank = True
            prev_was_list = False
        else:
            prev_was_blank = False
            if _LIST_ITEM_RE.match(inner):
                prev_was_list = True
            elif not is_indented:
                prev_was_list = False
        idx = line_end
    if chunk_start is not None and chunk_start < n:
        non_fenced.append((chunk_start, n))

    # 行内代码扫描按段落切分（不跨空行 \n\n 配对），并尊重段外反斜杠转义 \`。
    spans: List[Tuple[int, int]] = []
    blank_line_re = re.compile(r"\r?\n[ \t]*\r?\n")
    for cs, ce in non_fenced:
        # 把非围栏块按空行拆成段落子区间，避免跨段孤立反引号误配对吞掉中间的 <flops_ref>
        para_bounds: List[Tuple[int, int]] = []
        p_cur = cs
        for bm in blank_line_re.finditer(text, cs, ce):
            if bm.start() > p_cur:
                para_bounds.append((p_cur, bm.start()))
            p_cur = bm.end()
        if p_cur < ce:
            para_bounds.append((p_cur, ce))

        for ps, pe in para_bounds:
            if "`" not in text[ps:pe]:
                spans.append((ps, pe))
                continue
            i = ps
            plain_start = ps
            while i < pe:
                if text[i] != "`":
                    i += 1
                    continue
                if _is_escaped_char(text, i, ps):
                    i += 1
                    continue
                j = i
                while j < pe and text[j] == "`":
                    j += 1
                tick_len = j - i
                # CommonMark: 行内代码内部反斜杠是字面字符，不转义闭合反引号；仅匹配恰好 tick_len 个反引号。
                k = j
                close_end = -1
                while k < pe:
                    nxt = text.find("`", k, pe)
                    if nxt == -1:
                        break
                    k2 = nxt
                    while k2 < pe and text[k2] == "`":
                        k2 += 1
                    if k2 - nxt == tick_len:
                        close_end = k2
                        break
                    k = k2
                if close_end != -1:
                    if i > plain_start:
                        spans.append((plain_start, i))
                    i = close_end
                    plain_start = close_end
                else:
                    i = j
            if plain_start < pe:
                spans.append((plain_start, pe))
    return spans


def _parse_flops_ref_tag_attrs(attr_str: str) -> Optional[Tuple[str, int, int, str, str]]:
    """严格解析 `<flops_ref .../>` 属性串，返回 (path, start, end, device_id, mode)。

    规则：
    - 仅接受白名单属性（path/line_start/line_end/device_id/display/kind/title），双引号包裹，不允许重复键或杂项 token；
    - kind 若存在必须为 `local_file_lines`；title 即使模型抄自历史也会被忽略并由服务端重算；
    - path / line_start / line_end / device_id 全部走强校验（含 XML 实体反转义）。
    """
    if not attr_str or not attr_str.strip():
        return None
    attrs: Dict[str, str] = {}
    pos = 0
    length = len(attr_str)
    while pos < length:
        while pos < length and attr_str[pos].isspace():
            pos += 1
        if pos >= length:
            break
        m = _XML_ATTR_PAIR_RE.match(attr_str, pos)
        if not m:
            return None
        key = m.group(1)
        if key not in _ALLOWED_ASSISTANT_REF_ATTRS or key in attrs:
            return None
        attrs[key] = _flops_ref_attr_unescape(m.group(2))
        pos = m.end()
    kind_val = attrs.get("kind")
    if kind_val is not None and kind_val.strip() != "local_file_lines":
        return None
    display_raw = attrs.get("display")
    if display_raw is None or not display_raw.strip():
        mode = "inline"
    else:
        mode_norm = display_raw.strip().lower()
        if mode_norm not in _REF_MARKER_MODES:
            return None
        mode = mode_norm
    path = (attrs.get("path") or "").strip()
    device_id = (attrs.get("device_id") or "").strip()
    if not _is_valid_code_ref_path(path) or not _is_valid_code_ref_device_id(device_id):
        return None
    lines = _parse_code_ref_lines(attrs.get("line_start"), attrs.get("line_end"))
    if not lines:
        return None
    return path, lines[0], lines[1], device_id, mode


def _escape_invalid_flops_ref_tag(raw_tag: str) -> str:
    """将无效/不可信的 `<flops_ref ...>` 标签边界转义，防止新旧前端将其误渲为 pill 或伪造卡片。"""
    return raw_tag.replace("<", "&lt;").replace(">", "&gt;")


def _parse_ref_marker_body(body: str) -> Optional[Tuple[str, int, int, str, str]]:
    """兼容旧版 `[[ref:...]]` 内文解析 → (path, start, end, device_id, mode)。

    路径可含冒号（Windows 盘符），共享设备 ID 可含 `@shared:<owner>`，故从右往左切：
      [[ref:/p:40-52:devId]]        → mode='inline'
      [[ref:/p:40:devId]]           → 单行兼容（start=end=40）
      [[ref:/p:40-52:devId:card]]   → mode='card'
    与尖括号协议复用同一套路径 / 行号 / device_id 安全校验。"""
    s = str(body or "").strip()
    if not s:
        return None
    mode = "inline"
    i_tail = s.rfind(":")
    if i_tail > 0 and s[i_tail + 1 :].strip().lower() in _REF_MARKER_MODES:
        mode = s[i_tail + 1 :].strip().lower()
        s = s[:i_tail]
    # 共享设备 ID 形如 `<did>@shared:<owner>`，需先把整个 shared ID 作为末段切出。
    shared_idx = s.rfind("@shared:")
    if shared_idx > 0:
        i_dev = s.rfind(":", 0, shared_idx)
    else:
        i_dev = s.rfind(":")
    if i_dev <= 0:
        return None
    device_id = s[i_dev + 1 :].strip()
    rest = s[:i_dev]
    i_rng = rest.rfind(":")
    if i_rng <= 0:
        return None
    rng = rest[i_rng + 1 :].strip()
    path = rest[:i_rng].strip()
    if not _is_valid_code_ref_path(path) or not _is_valid_code_ref_device_id(device_id):
        return None
    mm = re.match(r"^(\d+)(?:\s*-\s*(\d+))?$", rng)
    if not mm:
        return None
    lines = _parse_code_ref_lines(mm.group(1), mm.group(2))
    if not lines:
        return None
    return path, lines[0], lines[1], device_id, mode


_REF_CARD_READ_NAV_TAIL_RE = re.compile(r"\n\n\[本次到第 \d+ 行[\s\S]*$")


async def _read_ref_card_excerpt(
    *,
    user_id: str,
    device_id: str,
    path: str,
    line_start: int,
    line_end: int,
    conversation_id: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Optional[str]:
    """card 模式：现场 local_read_file 回读 [line_start, line_end] 行的当前内容作卡片正文（用户可见，故意重读快照）。

    安全与性能门禁：
    - 若已注入 `_can_read_local_file_on_executor`，先校验执行端在线、共享授权有效且具备 `executor.files.read` 能力；
    - 显式传 `for_agent_vision=False`（阻止图片路径静默上传 COS）与 `ephemeral=True`（避免超时迟到结果污染 Redis park）；
    - 透传 `conversation_id` / `run_id`，确保共享执行端照常走 `record_shared_dispatch` 审计登记；
    - RPC `limit` 上限收口到 `_MAX_CARD_LINES + 1`（11 行），正文同时受行数（10 行）与字符数（`_MAX_CARD_CHARS`）双上限约束。"""
    dev = str(device_id or "").strip()
    if not dev or not _is_valid_code_ref_path(path) or not _is_valid_code_ref_device_id(dev):
        return None
    if _is_non_text_card_path(path):
        return None
    if _send_run_tool_and_wait_stream is None:
        return None
    if _can_read_local_file_on_executor is not None:
        try:
            allowed = await asyncio.to_thread(_can_read_local_file_on_executor, user_id, dev)
        except Exception as exc:
            logger.warning(f"[flops_ref:card] 校验执行端权限失败 dev={dev}: {exc}", exc_info=False)
            return None
        if not allowed:
            return None
    requested_span = int(line_end) - int(line_start) + 1
    if requested_span < 1:
        return None
    rpc_limit = min(requested_span, _MAX_CARD_LINES + 1)
    try:
        result = await _send_run_tool_and_wait_stream(
            user_id=user_id,
            device_id=dev,
            task_id=uuid.uuid4().hex,
            tool_name="local_read_file",
            arguments={
                "path": path,
                "offset": int(line_start),
                "limit": rpc_limit,
                "for_agent_vision": False,
            },
            stream_sink=None,
            timeout_seconds=_CARD_READ_SINGLE_TIMEOUT_SECONDS,
            conversation_id=conversation_id,
            ephemeral=True,
            run_id=run_id,
        )
    except Exception as exc:
        logger.warning(f"[flops_ref:card] 回读文件失败 path={path} dev={dev}: {exc}", exc_info=False)
        return None
    if not isinstance(result, dict):
        return None
    result = cast(Dict[str, Any], result)
    if result.get("kind") == "image":
        return None
    if result.get("success") is False or result.get("ok") is False:
        return None
    content = result.get("content")
    if not isinstance(content, str) or not content:
        return None
    content = _REF_CARD_READ_NAV_TAIL_RE.sub("", content)
    # 极端防线：正文若含闭合/嵌套标签串会破坏前端成对标签解析，插入零宽空格隔离。
    content = content.replace("</flops_ref>", "<\u200b/flops_ref>")
    content = _EXCERPT_NESTED_OPEN_RE.sub("<\u200bflops_ref", content)
    # card 行数 + 字符数双上限：避免引用过宽或单行压缩 JS 灌入超大正文。
    lines = content.split("\n")
    truncated = False
    if len(lines) > _MAX_CARD_LINES:
        total_hint = requested_span if requested_span > len(lines) else len(lines)
        content = "\n".join(lines[:_MAX_CARD_LINES])
        if len(content) > _MAX_CARD_CHARS:
            content = content[:_MAX_CARD_CHARS].rstrip()
        content += f"\n  … 共 {total_hint} 行（截断于 {_MAX_CARD_LINES} 行），点击跳转 Cocoder 查看完整文件"
        truncated = True
    if not truncated and len(content) > _MAX_CARD_CHARS:
        content = content[:_MAX_CARD_CHARS].rstrip() + "\n  … 内容过长已截断，点击跳转 Cocoder 查看完整文件"
    return content or None


def _collect_assistant_ref_edits(
    text: str,
) -> Tuple[
    List[Tuple[int, int, Tuple[str, int, int, str, str]]],
    List[Tuple[int, int, str]],
]:
    """扫描非代码区域，拆出通过校验的代码引用与需转义中和的无效/不可信 `<flops_ref>` 标签。"""
    valid_items: List[Tuple[int, int, Tuple[str, int, int, str, str]]] = []
    static_replacements: List[Tuple[int, int, str]] = []
    non_code_spans = _iter_non_code_spans(text)
    for span_start, span_end in non_code_spans:
        segment = text[span_start:span_end]
        if "<flops_ref" not in segment and "[[ref:" not in segment and "</flops_ref>" not in segment:
            continue
        for mk in _ASSISTANT_REF_TOKEN_RE.finditer(segment):
            abs_start = span_start + mk.start()
            abs_end = span_start + mk.end()
            if mk.group("legacy_body") is not None:
                parsed = _parse_ref_marker_body(mk.group("legacy_body"))
                if parsed is not None:
                    valid_items.append((abs_start, abs_end, parsed))
                continue
            if mk.group("self_attrs") is not None:
                parsed = _parse_flops_ref_tag_attrs(mk.group("self_attrs"))
                if parsed is not None:
                    valid_items.append((abs_start, abs_end, parsed))
                else:
                    static_replacements.append((abs_start, abs_end, _escape_invalid_flops_ref_tag(mk.group(0))))
                continue
            if mk.group("pair_attrs") is not None:
                # 无论模型是否在成对标签里塞了正文，都只解析属性、完全丢弃模型提供的 pair_body。
                parsed = _parse_flops_ref_tag_attrs(mk.group("pair_attrs"))
                if parsed is not None:
                    valid_items.append((abs_start, abs_end, parsed))
                else:
                    open_end = mk.group(0).find(">")
                    raw_open = mk.group(0)[: open_end + 1]
                    inner_body = mk.group("pair_body") or ""
                    static_replacements.append(
                        (
                            abs_start,
                            abs_end,
                            f"{_escape_invalid_flops_ref_tag(raw_open)}{inner_body}&lt;/flops_ref&gt;",
                        )
                    )
                continue
            if mk.group("unclosed_attrs") is not None or mk.group("stray_close") is not None:
                static_replacements.append((abs_start, abs_end, _escape_invalid_flops_ref_tag(mk.group(0))))
    return valid_items, static_replacements


def _apply_assistant_ref_edits(
    text: str,
    valid_items: List[Tuple[int, int, Tuple[str, int, int, str, str]]],
    static_replacements: List[Tuple[int, int, str]],
    card_excerpts: Optional[Dict[Tuple[str, str, int, int], Optional[str]]] = None,
) -> str:
    if not valid_items and not static_replacements:
        return text
    replacements: List[Tuple[int, int, str]] = list(static_replacements)
    for abs_start, abs_end, (path, ls, le, dev, mode) in valid_items:
        filename = re.split(r"[\\/]", path)[-1] or path
        r = {
            "kind": "local_file_lines",
            "title": f"{filename}:{ls}-{le}",
            "source": {"path": path, "line_start": ls, "line_end": le, "device_id": dev},
        }
        attrs = _flops_ref_assistant_attrs(r)
        excerpt = card_excerpts.get((dev, path, ls, le)) if (card_excerpts is not None and mode == "card") else None
        if excerpt is not None:
            block = f'<flops_ref {attrs} display="card">{excerpt}</flops_ref>'
        else:
            block = f'<flops_ref {attrs} display="inline"/>'
        replacements.append((abs_start, abs_end, block))

    replacements.sort(key=lambda item: item[0])
    out: List[str] = []
    cursor = 0
    for s_idx, e_idx, rep in replacements:
        out.append(text[cursor:s_idx])
        out.append(rep)
        cursor = e_idx
    out.append(text[cursor:])
    return "".join(out)


def _normalize_ref_markers_in_assistant_sync(text: str) -> str:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/flops_runner.py 打断快照路径引用
    """零 I/O 同步规范化（用于打断/取消快照）：补全有效引用为自闭合 inline、剥弃模型私自输出的正文、中和无效标签。"""
    if not text or ("<flops_ref" not in text and "[[ref:" not in text and "</flops_ref>" not in text):
        return text
    valid_items, static_replacements = _collect_assistant_ref_edits(text)
    return _apply_assistant_ref_edits(text, valid_items, static_replacements, card_excerpts=None)


async def _expand_ref_markers_in_assistant(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/flops_runner.py / server.py 引用
    text: str,
    *,
    fallback_device_id: str,
    user_id: str,
    allow_card_read: bool = True,
    conversation_id: Optional[str] = None,
    run_id: Optional[str] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> str:
    """规范化并补全 assistant 正文里的代码引用标记（主协议 `<flops_ref .../>`，兼容旧 `[[ref:...]]`）。

    核心不变式：
    - **跳过围栏代码块、缩进代码块与行内代码**，示例原样保留；
    - **绝不信任模型提供的标签内文或 title/kind**：成对 `<flops_ref ...>模型正文</flops_ref>` 一律丢弃模型内文；
      仅当调用方显式允许（`allow_card_read=True`，即非中间工具步且已打开 `/tools/on_executor/basic`）且属性通过严格校验、
      执行端具备在线 `executor.files.read` 权限时，才经授权执行端回读真实快照；
    - **无效/恶意/不完整 `<flops_ref ...>` 绝不触发读文件**，且边界转义为 `&lt;...&gt;` 防止客户端误渲；
    - **多个 card 回读去重、限流并发且受总时间预算与取消信号约束**，超时或取消立即降级为 inline pill。"""
    del fallback_device_id  # device_id 必须由有效引用显式携带，不做隐式兜底
    if not text or ("<flops_ref" not in text and "[[ref:" not in text and "</flops_ref>" not in text):
        return text

    valid_items, static_replacements = _collect_assistant_ref_edits(text)
    if not valid_items and not static_replacements:
        return text

    card_excerpts: Dict[Tuple[str, str, int, int], Optional[str]] = {}
    if allow_card_read and valid_items and not (is_cancelled and is_cancelled()):
        unique_card_keys: List[Tuple[str, str, int, int]] = []
        seen_card_keys: set[Tuple[str, str, int, int]] = set()
        for _, _, (path, ls, le, dev, mode) in valid_items:
            if mode != "card":
                continue
            ckey = (dev, path, ls, le)
            if ckey in seen_card_keys:
                continue
            seen_card_keys.add(ckey)
            if len(unique_card_keys) < _MAX_CARD_READS_PER_MESSAGE:
                unique_card_keys.append(ckey)
        if unique_card_keys:
            sem = asyncio.Semaphore(_CARD_READ_CONCURRENCY)

            async def _fetch_one(ckey: Tuple[str, str, int, int]) -> None:
                if is_cancelled and is_cancelled():
                    return
                dev, path, ls, le = ckey
                async with sem:
                    if is_cancelled and is_cancelled():
                        return
                    content = await _read_ref_card_excerpt(
                        user_id=user_id,
                        device_id=dev,
                        path=path,
                        line_start=ls,
                        line_end=le,
                        conversation_id=conversation_id,
                        run_id=run_id,
                    )
                    card_excerpts[ckey] = content

            tasks = [asyncio.create_task(_fetch_one(ck)) for ck in unique_card_keys]
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=_CARD_READ_BATCH_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "[flops_ref:card] 批量回读超过总预算 %.1fs，剩余卡片降级为 inline",
                    _CARD_READ_BATCH_TIMEOUT_SECONDS,
                )
                for t in tasks:
                    if not t.done():
                        t.cancel()

    return _apply_assistant_ref_edits(
        text, valid_items, static_replacements, card_excerpts=card_excerpts if allow_card_read else None
    )


def _is_standalone_user_turn(m: Any) -> bool:
    """regenerate / edit 锚点计数口径：真正独立的用户回合。
    排除 isMeta（附件 / 资源引用 / task_event 等）和 arrival=='injection'（立刻穿插——前端把它折叠进
    某条 assistant 回合、不另起独立气泡，故不计入 after_user_index）。arrival=='trigger'（待发队列
    自动发 / 后台事件触发的新一轮）是独立气泡、照常计入。
    必须与前端 VirtualMessageList.userCountBefore 的口径一致，否则 regenerate 安全闸会误判"非最新"。"""
    if not isinstance(m, dict):
        return False
    m = cast(Dict[str, Any], m)
    if m.get("role") != "user" or m.get("isMeta"):
        return False
    if m.get("arrival") == "injection":
        return False
    return True


def _extend_slice_include_following_is_meta_user(messages: List[Any], end_idx: int) -> int:
    """截断历史时保留紧跟在某条 user 之后的 isMeta user（如聊天附件元信息）。"""
    if end_idx < 0 or end_idx >= len(messages):
        return end_idx
    j = end_idx
    while j + 1 < len(messages):
        nxt = messages[j + 1]
        if isinstance(nxt, dict):
            nxt = cast(Dict[str, Any], nxt)
            if nxt.get("role") == "user" and nxt.get("isMeta"):
                j += 1
                continue
        break
    return j


_USER_INTERRUPT_TRAILING_MARK = "[用户手动打断回复]"


def _continue_agent_strip_trailing_user_interrupt(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/session_ops.py / server.py 引用
    messages: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], bool, Optional[int]]:
    """
    继续生成前：清理 cancel 时写入的「[用户手动打断回复]」——
    1) 反复弹掉**尾部**、仅为该文案（或空白）的 assistant 行（chat_v2 取消在 tool 结果后常追加此条）；
    2) 对剩余尾部 assistant 去掉正文后的「..\\n\\n[用户手动打断回复]」后缀；若去空且无害则弹栈。
    若最后只剩非 isMeta 的 user，则返回 after_user_index 走 regenerate 分支。

    返回: (new_messages, modified, or_regenerate_after_user_index|None)
    """
    if not messages:
        return [], False, None
    out: List[Dict[str, Any]] = [dict(m) for m in messages]
    _MARK = _USER_INTERRUPT_TRAILING_MARK
    changed = False

    def _tail_non_is_meta_index() -> int:
        k = len(out) - 1
        while k >= 0 and out[k].get("role") == "user" and out[k].get("isMeta"):
            k -= 1
        return k

    def _after_user_index_at_message_index(j: int) -> int:
        u = 0
        for k, m in enumerate(out):
            if not _is_standalone_user_turn(m):
                continue
            if k == j:
                return u
            u += 1
        return -1

    def _return_if_user_tail() -> Optional[Tuple[List[Dict[str, Any]], bool, int]]:
        j = _tail_non_is_meta_index()
        if j < 0:
            return None
        if out[j].get("role") == "user" and not out[j].get("isMeta") and changed:
            uix = _after_user_index_at_message_index(j)
            if uix < 0:
                return (out, True, 0)
            return (out, True, uix)
        return None

    # 1) 只含打断文案的整段 assistant（常见于取消流末尾单独一行）
    while True:
        j = _tail_non_is_meta_index()
        if j < 0:
            u = _return_if_user_tail()
            return u if u is not None else (out, changed, None)
        if out[j].get("role") != "assistant":
            break
        m = out[j]
        tcs = m.get("tool_calls")
        has_tcs = bool(tcs) and isinstance(tcs, list) and len(cast(List[Any], tcs)) > 0
        c = m.get("content")
        if not isinstance(c, str):
            break
        t = c.rstrip()
        if t == _MARK and not has_tcs:
            del out[j]
            changed = True
            u = _return_if_user_tail()
            if u is not None:
                return u[0], u[1], u[2]
            continue
        break

    # 2) 尾部 assistant 上剥掉 “…[用户手动打断回复]”
    j = _tail_non_is_meta_index()
    if j >= 0 and out[j].get("role") == "assistant":
        m = out[j]
        c = m.get("content")
        tcs = m.get("tool_calls")
        has_tcs = bool(tcs) and isinstance(tcs, list) and len(cast(List[Any], tcs)) > 0
        if isinstance(c, str):
            t = c.rstrip()
            if t.endswith(_MARK) and t != _MARK:
                new_t = t[: -len(_MARK)].rstrip()
                if not new_t and not has_tcs:
                    del out[j]
                    changed = True
                elif not new_t and has_tcs:
                    out[j] = {**m, "content": ""}
                    changed = True
                else:
                    out[j] = {**m, "content": new_t}
                    changed = True
    u2 = _return_if_user_tail()
    if u2 is not None:
        return u2[0], u2[1], u2[2]
    return out, changed, None


def _apply_regenerate_user_message_replace(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/regenerate_prep.py / server.py 引用
    messages: List[Dict[str, Any]],
    message: Any,
    flops_attachment_meta: List[Dict[str, Any]],
    flops_refs_meta: List[Dict[str, Any]],
    *,
    active_device_id: Optional[str],
    meta_refs_override: Optional[List[Dict[str, Any]]] = None,
) -> int:
    """重新回答时若请求携带 message：就地替换截断后最后一条非 isMeta user 的正文与 metadata，并重建紧随其后的 isMeta（附件、资源引用）。

    返回 ``last_real``——被就地改正文的那条 user 消息下标。它同时是"本轮未改动前缀"的长度
    K（``messages[0:last_real]`` 全部原封不动，``[last_real]`` 正文被换、其后是新建 isMeta），
    供 save 的前缀截断快路径用（见 store._write_messages_prefix_trim）。"""
    last_real: Optional[int] = None
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if _is_standalone_user_turn(m):
            last_real = i
            break
    if last_real is None:
        raise HTTPException(status_code=400, detail="No user message to replace")
    # 先验证/准备引用替换，失败时不截断历史，也不把解密失败误作主动清空。
    replacement = (
        replace_message_flops_refs(messages[last_real], flops_refs_meta)
        if flops_refs_meta else clear_message_flops_refs(messages[last_real])
    )
    chain_end = _extend_slice_include_following_is_meta_user(messages, last_real)
    if chain_end > last_real:
        del messages[last_real + 1 : chain_end + 1]
    um = messages[last_real]
    _prev_meta_raw = replacement.get("metadata")
    prev_meta: Dict[str, Any] = cast(Dict[str, Any], _prev_meta_raw) if isinstance(_prev_meta_raw, dict) else {}
    _umeta: Dict[str, Any] = {**prev_meta}
    _umeta["timestamp"] = datetime.now(timezone.utc).isoformat()
    from infra.device_attribution import current_origin_device_id
    _umeta['origin_device_id'] = current_origin_device_id()
    if active_device_id:
        _umeta["device_id"] = active_device_id
    if flops_attachment_meta:
        _umeta["flops_attachments"] = flops_attachment_meta
    else:
        _umeta.pop("flops_attachments", None)
    # Explicit replacement is authoritative even when the new encrypted text is
    # short. The storage boundary consumes this transient flag before writing.
    um.pop("content_ciphertext", None)
    um["_content_is_replacement"] = True
    um["content"] = message
    um["metadata"] = _umeta
    if flops_attachment_meta:
        messages.append(
            {
                "role": "user",
                "content": _format_flops_attachment_is_meta_content(flops_attachment_meta),
                "isMeta": True,
            }
        )
    if flops_refs_meta:
        render_refs = meta_refs_override if meta_refs_override is not None else flops_refs_meta
        messages.append(
            {
                "role": "user",
                "content": _format_flops_refs_is_meta_content(render_refs),
                "isMeta": True,
            }
        )
    return last_real


def _client_chat_message_nonempty(message: Any) -> bool:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/request_intent.py / server.py 引用
    if isinstance(message, str):
        return bool(message.strip())
    if isinstance(message, list):
        return len(cast(List[Any], message)) > 0
    return bool(message)


def replay_opened_tool_packages_from_messages(messages: List[Dict[str, Any]]) -> List[str]:
    """按历史重放 open/close_tool_packages，得到截断后应有的已开包列表。实现在框架
    ``Session.opened_packages_from_history``（开关包语义归框架）；失败的工具调用不计入。"""
    from flops_agent import Session
    from agent.tools.ref_auto_open import filter_failed_package_action_messages
    return Session.opened_packages_from_history(
        filter_failed_package_action_messages(messages),
        open_action_name="open_tool_packages",
        close_action_name="close_tool_packages",
    )


from agent.tools.executor_routing import _online_executor_device_ids  # noqa: E402


def _session_default_device_id_for_prompt(conversation: Dict[str, Any], online_executors: List[Dict[str, Any]]) -> str:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/flops_runner.py / routers/admin.py / server.py 引用
    """仅用于简报展示：显式默认执行端且仍在线时返回。优先新 key session_default_device_id；旧用户数据回退 session_default_executor_id / active_executor_id。"""
    if not isinstance(conversation, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— conversation 来自 session.meta 等 Redis/JSON 持久化数据，运行时类型不受静态声明保证
        return ""
    online_ids = set(_online_executor_device_ids(online_executors))
    for k in ("session_default_device_id", "session_default_executor_id", "active_executor_id"):
        sid = str(conversation.get(k) or "").strip()
        if sid and sid in online_ids:
            return sid
    return ""

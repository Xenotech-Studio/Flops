"""Message normalization, attachments, vision-inject and ref markers.

Turns raw client chat messages into canonical/LLM message shapes: multimodal
normalization, flops_attachment extraction + meta rendering, agent-vision
injection, flops_refs, ``[[ref:...]]`` marker expansion, regenerate/interrupt
handling, and recent-dialog context collection.  Split out of tool_defs.py.

Server-local deps are late-bound (injected by server.py at startup):
``_enqueue_video_preview_job``, ``_send_run_tool_and_wait_stream``.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

from fastapi import HTTPException
from infra.upload_metadata import get_upload_metadata

from .message_crypto import clear_message_flops_refs, replace_message_flops_refs
from .message_metadata import format_message_metadata as format_message_metadata
from .conversation_refs import KINDS as CONVERSATION_REF_KINDS, normalize_ref, resolve_meta_refs

logger = logging.getLogger(__name__)

# ── late-bound server globals (set by server.py startup wiring) ──
_enqueue_video_preview_job: Any = None
_send_run_tool_and_wait_stream: Any = None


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


def _build_agent_vision_inject_user_message(items: List[Dict[str, Any]]) -> Dict[str, Any]:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/flops_runner.py / server.py 引用
    """把 agent 本轮工具取到的图片打包成一条 isMeta user,携带 image_url part。

    来源不止 local_read_file(还有 local_browser_screenshot 截图、fetch_url 抓网上的图),
    故文案不写死具体工具名。"""
    header = "[系统元信息 · 非用户原话] agent 上一步通过工具取到了以下图片,以下是图像内容(下条 image_url 由系统直传 LLM 视觉通道,非用户上传):"
    summary_lines = [header]
    for i, it in enumerate(items, 1):
        fn = it.get("filename") or it.get("path") or "image"
        dims = ""
        if it.get("width") and it.get("height"):
            dims = f"{int(it['width'])}x{int(it['height'])}"
            if it.get("resized") and it.get("original_width") and it.get("original_height"):
                dims = f"{int(it['original_width'])}x{int(it['original_height'])} → {dims}(已缩)"
        size_kb = ""
        if isinstance(it.get("displayed_bytes"), int):
            size_kb = f"{it['displayed_bytes'] // 1024}KB"
        extras = " ".join(s for s in [dims, size_kb] if s)
        line = f"{i}. {fn}"
        if extras:
            line += f" ({extras})"
        summary_lines.append(line)
    parts: List[Dict[str, Any]] = [
        {"type": "text", "text": "\n".join(summary_lines)},
    ]
    for it in items:
        url = str(it.get("url") or "").strip()
        if not url:
            continue
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return {"role": "user", "content": parts, "isMeta": True}


def _extract_agent_vision_attachment_from_local_read_file_result(
    result: Any,
) -> Optional[Dict[str, Any]]:
    """识别单个图片形态结果。仅当 kind=='image' 且 url 非空时返回归一化字段,否则 None。"""
    if not isinstance(result, dict):
        return None
    result = cast(Dict[str, Any], result)
    if result.get("kind") != "image":
        return None
    url = str(result.get("url") or "").strip()
    if not url:
        return None
    return {
        "url": url,
        "path": result.get("path") or result.get("source_url") or "",
        "filename": result.get("filename") or "",
        "mime_type": result.get("mime_type") or "",
        "width": result.get("width"),
        "height": result.get("height"),
        "displayed_bytes": result.get("displayed_bytes"),
        "resized": bool(result.get("resized")),
        "original_width": result.get("original_width"),
        "original_height": result.get("original_height"),
    }


def _extract_agent_vision_attachments_from_tool_result(result: Any) -> List[Dict[str, Any]]:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/flops_runner.py 引用
    """从工具结果里收集所有图片形态条目,供 agent 视觉注入。

    两种形态:结果本身就是图片(local_read_file / local_browser_screenshot / 单条 fetch_url),
    或结果带 results 映射、其中若干条是图片(fetch_url 批量取多个 URL)。"""
    one = _extract_agent_vision_attachment_from_local_read_file_result(result)
    if one is not None:
        return [one]
    if not isinstance(result, dict):
        return []
    result = cast(Dict[str, Any], result)
    rows = result.get("results")
    if not isinstance(rows, dict):
        return []
    rows = cast(Dict[str, Any], rows)
    out: List[Dict[str, Any]] = []
    for row in rows.values():
        item = _extract_agent_vision_attachment_from_local_read_file_result(row)
        if item is not None:
            out.append(item)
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


_REF_MARKER_RE = re.compile(r"\[\[ref:(.+?)\]\]", re.DOTALL)


_REF_MARKER_MODES = ("inline", "card")


def _parse_ref_marker_body(body: str) -> Optional[Tuple[str, int, int, str, str]]:
    """从 [[ref:...]] 内文解析 (path, start, end, device_id, mode)。路径可含冒号（Windows 盘符），故从右往左切。

    支持可选的第 5 段「显示模式」后缀：
      [[ref:/p:40-52:devId]]        → mode='inline'（默认，行内 pill）
      [[ref:/p:40-52:devId:card]]   → mode='card'（代码片段卡片）
    先看末段是否是已知 mode 关键字（card/inline）；是则剥掉它、mode 取之，剩下按老口径切
    device_id / range / path；否则末段即 device_id、mode 退化为 inline。
    解析/校验失败返回 None（标记原样保留）。device_id 恰为 'card'/'inline' 的极端情形不支持（设备 ID 皆 dev_ 前缀）。"""
    s = str(body or "").strip()
    mode = "inline"
    i_tail = s.rfind(":")
    if i_tail > 0 and s[i_tail + 1:].strip().lower() in _REF_MARKER_MODES:
        mode = s[i_tail + 1:].strip().lower()
        s = s[:i_tail]
    i_dev = s.rfind(":")
    if i_dev <= 0:
        return None
    device_id = s[i_dev + 1:].strip()
    rest = s[:i_dev]
    i_rng = rest.rfind(":")
    if i_rng <= 0:
        return None
    rng = rest[i_rng + 1:].strip()
    path = rest[:i_rng].strip()
    mm = re.match(r"^(\d+)\s*-\s*(\d+)$", rng)
    if not path or not device_id or not mm:
        return None
    start, end = int(mm.group(1)), int(mm.group(2))
    if start < 1 or end < start:
        return None
    return path, start, end, device_id, mode


_REF_CARD_READ_NAV_TAIL_RE = re.compile(r"\n\n\[本次到第 \d+ 行[\s\S]*$")


async def _read_ref_card_excerpt(
    *, user_id: str, device_id: str, path: str, line_start: int, line_end: int
) -> Optional[str]:
    """card 模式：现场 local_read_file 回读 [line_start, line_end] 行的当前内容作卡片正文（用户可见，故意重读快照）。
    执行端离线 / 读失败 / 命中图片 → 返回 None（调用方退化为行内 pill）。"""
    dev = str(device_id or "").strip()
    if not dev:
        return None
    try:
        result = await _send_run_tool_and_wait_stream(
            user_id=user_id,
            device_id=dev,
            task_id=uuid.uuid4().hex,
            tool_name="local_read_file",
            arguments={"path": path, "offset": int(line_start), "limit": int(line_end) - int(line_start) + 1},
            stream_sink=None,
            timeout_seconds=12.0,
        )
    except Exception as exc:
        logger.warning(f"[[ref:card]] 回读文件失败 path={path} dev={dev}: {exc}", exc_info=False)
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
    # 极端防线：正文若含闭合串会截断前端成对标签解析，替换成等宽占位符。
    content = content.replace("</flops_ref>", "<​/flops_ref>")
    # card 行数硬上限：引用区间过宽时截断，避免整文件灌入卡片。
    _MAX_CARD_LINES = 10
    lines = content.split("\n")
    if len(lines) > _MAX_CARD_LINES:
        content = "\n".join(lines[:_MAX_CARD_LINES])
        content += f"\n  … 共 {len(lines)} 行（截断于 {_MAX_CARD_LINES} 行），点击跳转 Cocoder 查看完整文件"
    return content or None


async def _expand_ref_markers_in_assistant(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/flops_runner.py / server.py 引用
    text: str, *, fallback_device_id: str, user_id: str
) -> str:
    """把 assistant 正文里所有 [[ref:...]] 标记替换成 <flops_ref> 标签。

    两种显示模式（末段 mode 后缀，见 `_parse_ref_marker_body`）：
      - inline（默认）：纯元信息自闭合 `<flops_ref ... display="inline"/>`，前端渲染行内 pill；不读远端文件、不嵌 excerpt
        （快照会过期、污染历史正文、每轮复读增 token——详见上方段落）。
      - card：现场 local_read_file 回读该行段当前内容，emit 成对 `<flops_ref ... display="card">excerpt</flops_ref>`
        代码片段卡片。excerpt 是用户可见内容，重读是刻意为之；回读失败则退化为 inline pill。
    解析失败的标记原样保留。"""
    if not text or "[[ref:" not in text:
        return text
    matches = list(_REF_MARKER_RE.finditer(text))
    if not matches:
        return text
    replacements: List[Tuple[int, int, str]] = []  # (start_idx, end_idx, replacement_str)
    for mk in matches:
        parsed = _parse_ref_marker_body(mk.group(1))
        if not parsed:
            continue
        path, ls, le, device_id, mode = parsed
        dev = device_id or str(fallback_device_id or "").strip()
        filename = re.split(r"[\\/]", path)[-1] or path
        r = {
            "kind": "local_file_lines",
            "title": f"{filename}:{ls}-{le}",
            "source": {"path": path, "line_start": ls, "line_end": le, "device_id": dev},
        }
        attrs = _flops_ref_assistant_attrs(r)
        excerpt = None
        if mode == "card":
            excerpt = await _read_ref_card_excerpt(
                user_id=user_id, device_id=dev, path=path, line_start=ls, line_end=le
            )
        if excerpt is not None:
            block = f'<flops_ref {attrs} display="card">{excerpt}</flops_ref>'
        else:
            block = f'<flops_ref {attrs} display="inline"/>'
        replacements.append((mk.start(), mk.end(), block))
    if not replacements:
        return text
    out: List[str] = []
    cursor = 0
    for s_idx, e_idx, rep in replacements:
        out.append(text[cursor:s_idx])
        out.append(rep)
        cursor = e_idx
    out.append(text[cursor:])
    return "".join(out)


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

"""WATCH/MULTI/EXEC patch conv root meta 的 attachments[*].preview，并发安全。

为什么不用 save_merged_conversation：那是写全套 root + message_order + 各 message:* 子键，
worker 持有的 conversation 副本可能已过期（chat_stream 同时在写新消息），整体覆盖会丢消息。
attachments 字段只在 root meta JSON 上，单 key patch + WATCH 就够。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional


logger = logging.getLogger(__name__)


def _decode_redis_value(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str):
        return raw
    return None


def patch_attachment_preview(
    r: Any,
    conv_key: str,
    attachment_url: str,
    preview_patch: Dict[str, Any],
    *,
    max_retries: int = 8,
) -> bool:
    """把 conv root meta 里 url 匹配的 attachment 的 `preview` 字段替换为 preview_patch。

    并发安全：WATCH(conv_key) → GET → 改 → MULTI SET → EXEC；EXEC 失败（被并发改写）retry。

    返回 True 表示写入成功（含 attachment 不存在的 no-op 返回 False）。
    """
    url = (attachment_url or "").strip()
    if not url:
        return False
    for attempt in range(max(1, int(max_retries))):
        with r.pipeline() as pipe:
            try:
                pipe.watch(conv_key)
                raw = pipe.get(conv_key)
                payload = _decode_redis_value(raw)
                if payload is None:
                    pipe.unwatch()
                    return False
                try:
                    meta = json.loads(payload)
                except json.JSONDecodeError:
                    pipe.unwatch()
                    return False
                items = meta.get("attachments")
                if not isinstance(items, list):
                    pipe.unwatch()
                    return False
                found = False
                for it in items:
                    if isinstance(it, dict) and str(it.get("url") or "").strip() == url:
                        it["preview"] = dict(preview_patch)
                        found = True
                        break
                if not found:
                    pipe.unwatch()
                    return False
                pipe.multi()
                pipe.set(conv_key, json.dumps(meta, ensure_ascii=False))
                pipe.execute()
                return True
            except Exception as e:
                # redis.WatchError 在不同版本的 redis-py 命名不一，统一按异常名兜
                if type(e).__name__ == "WatchError":
                    continue
                logger.exception("patch_attachment_preview failed: conv_key=%s url=%s", conv_key, url)
                return False
    logger.warning("patch_attachment_preview WATCH retry exhausted: conv_key=%s url=%s", conv_key, url)
    return False


def read_preview_state(r: Any, conv_key: str, attachment_url: str) -> Optional[Dict[str, Any]]:
    """读取单条 attachment 的 preview 字段（找不到 attachment 返回 None；attachment 在但没 preview 返回 {}）。"""
    url = (attachment_url or "").strip()
    if not url:
        return None
    raw = r.get(conv_key)
    payload = _decode_redis_value(raw)
    if payload is None:
        return None
    try:
        meta = json.loads(payload)
    except json.JSONDecodeError:
        return None
    items = meta.get("attachments")
    if not isinstance(items, list):
        return None
    for it in items:
        if isinstance(it, dict) and str(it.get("url") or "").strip() == url:
            pv = it.get("preview")
            return dict(pv) if isinstance(pv, dict) else {}
    return None

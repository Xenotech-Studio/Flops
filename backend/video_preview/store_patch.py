"""Preview 状态的两份存储：

1. **conv root meta `attachments[*].preview`** —— 嵌在 conv 里方便 GET conv 时一并返回，
   写回用 WATCH/MULTI/EXEC 只 patch root key（不动 messages 子键，避免覆盖并发写）。
2. **URL 键 sidecar** —— `video_preview:by_url:{b64(sha256(url))}` → JSON。任何上下文
   （chat / doc / 未来 flowdrive）只要拿到 URL 就能查到 preview，跨容器 / 跨存储工作。
   是 polling 端点 `GET /api/preview/by-url` 的来源。

worker 写入时两边都写：conv 那份是"在某次对话里"的视图，sidecar 是"对这个 URL 本身"的视图。
读取时由调用方按场景选：modal 先看嵌入的，再用 URL sidecar 兜底（doc 里的 file_attachment
节点没有嵌入字段，必须查 sidecar）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, cast


logger = logging.getLogger(__name__)


_URL_SIDECAR_PREFIX = "video_preview:by_url:"


def url_sidecar_key(url: str) -> str:
    """把 URL 哈希成定长 Redis key（避免长 URL 把 key 撑爆 / 含特殊字符）。"""
    h = hashlib.sha256((url or "").strip().encode("utf-8")).digest()
    return _URL_SIDECAR_PREFIX + base64.urlsafe_b64encode(h).decode("ascii").rstrip("=")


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
    for _attempt in range(max(1, int(max_retries))):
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
                for it in cast(List[Any], items):
                    if not isinstance(it, dict):
                        continue
                    it_dict = cast(Dict[str, Any], it)
                    if str(it_dict.get("url") or "").strip() == url:
                        it_dict["preview"] = dict(preview_patch)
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


def patch_url_preview_sidecar(r: Any, url: str, preview_patch: Dict[str, Any]) -> bool:
    """覆盖写 URL 维度的 preview sidecar。无并发风险（只此 worker 写、消费方只读）。"""
    u = (url or "").strip()
    if not u:
        return False
    try:
        r.set(url_sidecar_key(u), json.dumps(preview_patch, ensure_ascii=False))
        return True
    except Exception:
        logger.exception("patch_url_preview_sidecar failed: %s", u)
        return False


def read_url_preview_sidecar(r: Any, url: str) -> Optional[Dict[str, Any]]:
    """读 URL sidecar；找不到返回 None。"""
    u = (url or "").strip()
    if not u:
        return None
    try:
        raw = r.get(url_sidecar_key(u))
    except Exception:
        return None
    payload = _decode_redis_value(raw)
    if payload is None:
        return None
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return cast(Dict[str, Any], data) if isinstance(data, dict) else None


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
    for it in cast(List[Any], items):
        if not isinstance(it, dict):
            continue
        it_dict = cast(Dict[str, Any], it)
        if str(it_dict.get("url") or "").strip() == url:
            pv = it_dict.get("preview")
            return dict(cast(Dict[str, Any], pv)) if isinstance(pv, dict) else {}
    return None

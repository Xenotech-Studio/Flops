"""服务器启动时扫一遍 conv root meta，把 pending 状态的视频预览任务重新 enqueue。

挡的是：上一次进程在转码途中崩 / OOM kill，attachment.preview.state 永远卡在 pending。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, cast

from .store_patch import _decode_redis_value  # pyright: ignore[reportPrivateUsage] —— 同包内部共用
from .worker import enqueue_preview_job


logger = logging.getLogger(__name__)


def recover_pending_on_boot(r: Any, *, max_scan: int = 50000) -> int:
    """扫 `conversation:*:*` root meta，对 attachments[*].preview.state == 'pending' 的重新 enqueue。

    返回 enqueue 成功条数。重复 enqueue 已在飞行的不会重复跑（worker in-process dedup）。
    """
    n = 0
    scanned = 0
    try:
        for conv_key in r.scan_iter(match="conversation:*:*", count=500):
            scanned += 1
            if scanned > max_scan:
                logger.warning("video_preview boot recover stopped at max_scan=%d", max_scan)
                break
            try:
                raw = r.get(conv_key)
            except Exception:
                continue
            payload = _decode_redis_value(raw)
            if not payload:
                continue
            try:
                meta = json.loads(payload)
            except json.JSONDecodeError:
                continue
            items = meta.get("attachments")
            if not isinstance(items, list):
                continue
            for it_raw in cast(List[Any], items):
                if not isinstance(it_raw, dict):
                    continue
                it = cast(Dict[str, Any], it_raw)
                pv = it.get("preview")
                if not isinstance(pv, dict):
                    continue
                pv = cast(Dict[str, Any], pv)
                if pv.get("state") != "pending":
                    continue
                url = str(it.get("url") or "").strip()
                if not url:
                    continue
                key = conv_key.decode("utf-8") if isinstance(conv_key, bytes) else str(conv_key)
                mt = it.get("mime_type")
                if enqueue_preview_job(
                    key,
                    url,
                    filename=str(it.get("filename") or ""),
                    mime_type=mt if isinstance(mt, str) else None,
                ):
                    n += 1
    except Exception:
        logger.exception("video_preview boot recover scan failed")
    if n:
        logger.info("video_preview boot recover: re-enqueued %d pending job(s)", n)
    return n

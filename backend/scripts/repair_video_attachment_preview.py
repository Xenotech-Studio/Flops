#!/usr/bin/env python3
"""为既有视频附件补打预览镜像。

适用：附件镜像功能上线前已经传上去的非浏览器友好编码视频（mpeg4 / hevc / ...）。
对每条 video/* 附件，按 `video_preview.run_preview_job_sync` 走完整 probe → 转码 → 上传流程，
然后把 preview 字段 patch 回 conv root meta。

用法（仓库根目录）：
  python3 backend/scripts/repair_video_attachment_preview.py \\
      --conv-id ed54241426046918a272c55fb89adfb2 --user-id steven
  python3 backend/scripts/repair_video_attachment_preview.py --user-id steven --all
  python3 backend/scripts/repair_video_attachment_preview.py --all  # 全用户全 conv

默认跳过 preview.state ∈ {ready, skipped}；--force 重新处理；--include-failed 把 failed 重试。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
# 仓库根（含 config.py，提供腾讯云凭证）也需要在 path 上，让 flow_upload 的凭证查找走 host config.py
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import redis  # type: ignore

from video_preview.worker import run_preview_job_sync, set_redis_client


def _connect():
    try:
        from user_system.user_apis import REDIS_HOST, REDIS_PORT, REDIS_USER_DB  # type: ignore
    except ImportError:
        REDIS_HOST, REDIS_PORT, REDIS_USER_DB = "127.0.0.1", 6379, 7
    return redis.Redis(
        host=REDIS_HOST, port=REDIS_PORT, db=REDIS_USER_DB, decode_responses=False
    )


def _load_root_meta(r, conv_key: str) -> Optional[Dict[str, Any]]:
    raw = r.get(conv_key)
    if raw is None:
        return None
    try:
        payload = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        meta = json.loads(payload)
    except Exception:
        return None
    return meta if isinstance(meta, dict) else None


def _iter_target_conv_keys(r, user_id: Optional[str], conv_id: Optional[str], all_flag: bool) -> List[str]:
    if conv_id and user_id:
        return [f"conversation:{user_id}:{conv_id}"]
    keys: List[str] = []
    pattern = f"conversation:{user_id}:*" if user_id else "conversation:*:*"
    for k in r.scan_iter(match=pattern, count=500):
        key = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        # 只要根 key（3 段），跳过 message_order / message:xxx / compaction:xxx 等子键
        if key.count(":") != 2:
            continue
        keys.append(key)
    return keys


def _should_process(preview: Optional[Dict[str, Any]], force: bool, include_failed: bool) -> bool:
    if force:
        return True
    if not isinstance(preview, dict):
        return True  # 缺 preview 字段一律处理
    state = preview.get("state")
    if state in ("ready", "skipped"):
        return False
    if state == "failed" and not include_failed:
        return False
    # pending / 其他未知状态：处理
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--conv-id", help="单条 conv 修复；需配合 --user-id")
    ap.add_argument("--user-id", help="只扫该用户；与 --conv-id 同用直达单 conv")
    ap.add_argument("--all", action="store_true", help="扫全部对话（与 --user-id / --conv-id 互斥时优先级最低）")
    ap.add_argument("--force", action="store_true", help="忽略已 ready / skipped，全部重新处理")
    ap.add_argument("--include-failed", action="store_true", help="把已 failed 的也重试")
    ap.add_argument("--dry-run", action="store_true", help="只打印要处理的附件，不真正下载/转码/上传")
    args = ap.parse_args()

    if not args.conv_id and not args.user_id and not args.all:
        ap.error("必须至少给一个范围参数：--conv-id+--user-id / --user-id / --all")
    if args.conv_id and not args.user_id:
        ap.error("--conv-id 必须配 --user-id")

    r = _connect()
    set_redis_client(r)

    conv_keys = _iter_target_conv_keys(r, args.user_id, args.conv_id, args.all)
    if not conv_keys:
        print("没找到任何对话 key", file=sys.stderr)
        return 1

    print(f"# 扫描 {len(conv_keys)} 个对话 ...")
    total_video = 0
    total_processed = 0
    rows: List[Dict[str, Any]] = []
    for conv_key in conv_keys:
        meta = _load_root_meta(r, conv_key)
        if not meta:
            continue
        items = meta.get("attachments")
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            mt = (it.get("mime_type") or "").lower()
            if not mt.startswith("video/"):
                continue
            total_video += 1
            url = str(it.get("url") or "").strip()
            if not url:
                continue
            preview_before = it.get("preview") if isinstance(it.get("preview"), dict) else None
            state_before = (preview_before or {}).get("state") if isinstance(preview_before, dict) else None
            if not _should_process(preview_before, args.force, args.include_failed):
                continue
            print(f"  → {conv_key}  {url}  (state_before={state_before})")
            if args.dry_run:
                rows.append({
                    "conv_key": conv_key, "url": url, "state_before": state_before,
                    "state_after": "(dry-run skipped)",
                })
                continue
            try:
                preview_after = run_preview_job_sync(
                    conv_key, url,
                    filename=str(it.get("filename") or ""),
                    mime_type=mt,
                )
            except Exception as e:
                preview_after = {"state": "failed", "error": f"unhandled: {type(e).__name__}: {e}"}
            total_processed += 1
            rows.append({
                "conv_key": conv_key,
                "url": url,
                "state_before": state_before,
                "state_after": preview_after.get("state"),
                "source_codec": preview_after.get("source_codec"),
                "mirror_url": preview_after.get("url"),
                "error": preview_after.get("error"),
            })

    print()
    print(f"# 共 video 附件 {total_video} 条；本次处理 {total_processed} 条")
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)

#!/usr/bin/env python3
"""
回填对话级 mentioned_devices 清单（一次性脚本）。

新规则：对话根 meta 维护一个 `mentioned_devices` 列表，每条 {device_id, first_seen_at, last_seen_at}，
按 device_id 去重。新增写入点已在线运行（server.py 的 chat handler + 工具调用 hook），但老对话
没走过新写入点，需要扫历史消息把已使用过的执行端补进列表。

扫描来源：
  - role=user 的 metadata.device_id（Desktop 客户端发起的请求会带）
  - role=tool 的 content（JSON）里 result.device_id（由 _augment_local_result_with_executor 注入）

用法（仓库根目录或 backend/ 下，与 backfill_conversation_attachments.py 同级）：
  python3 backend/scripts/backfill_conversation_mentioned_devices.py --dry-run
  python3 backend/scripts/backfill_conversation_mentioned_devices.py
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import redis  # type: ignore

from conversation_system.store import (
    list_conversation_root_keys,
    load_merged_conversation,
    parse_conversation_key,
    save_merged_conversation,
)


def _connect():
    try:
        from user_system.user_apis import REDIS_HOST, REDIS_PORT, REDIS_USER_DB
    except ImportError:
        REDIS_HOST, REDIS_PORT, REDIS_USER_DB = "127.0.0.1", 6379, 7
    return redis.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        db=REDIS_USER_DB,
        decode_responses=False,
    )


def _coerce_str(v: Any) -> str:
    return str(v).strip() if v is not None else ""


def _extract_from_messages(messages: List[Any], fallback_ts: str) -> Dict[str, Dict[str, str]]:
    """返回 {device_id: {first_seen_at, last_seen_at}}（按出现顺序累计）。"""
    out: Dict[str, Dict[str, str]] = {}

    def _record(dev: str, ts: str) -> None:
        if not dev:
            return
        ts = ts or fallback_ts
        if dev not in out:
            out[dev] = {"first_seen_at": ts, "last_seen_at": ts}
        else:
            out[dev]["last_seen_at"] = ts

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        msg_ts = _coerce_str(meta.get("timestamp")) if isinstance(meta, dict) else ""

        if role == "user":
            dev = _coerce_str(meta.get("device_id")) if isinstance(meta, dict) else ""
            if dev:
                _record(dev, msg_ts)
            continue

        if role == "tool":
            content = msg.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            try:
                result = json.loads(content)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(result, dict):
                continue
            dev = _coerce_str(result.get("device_id"))
            if dev:
                _record(dev, msg_ts)
            continue

    return out


def _merge_into_existing(
    existing: Any, scanned: Dict[str, Dict[str, str]]
) -> Tuple[List[Dict[str, Any]], int]:
    """合并扫描结果到现有列表：保留已有条目的 first_seen_at，更新 last_seen_at；
    返回 (合并后列表, 新增条目数)。"""
    base: List[Dict[str, Any]] = []
    seen: Dict[str, Dict[str, Any]] = {}
    if isinstance(existing, list):
        for it in existing:
            if not isinstance(it, dict):
                continue
            dev = _coerce_str(it.get("device_id"))
            if not dev or dev in seen:
                continue
            entry = dict(it)
            seen[dev] = entry
            base.append(entry)
    added = 0
    for dev, info in scanned.items():
        if dev in seen:
            cur = seen[dev]
            cur_ls = _coerce_str(cur.get("last_seen_at"))
            new_ls = info["last_seen_at"]
            if new_ls and (not cur_ls or new_ls > cur_ls):
                cur["last_seen_at"] = new_ls
            if not _coerce_str(cur.get("first_seen_at")):
                cur["first_seen_at"] = info["first_seen_at"]
        else:
            base.append(
                {
                    "device_id": dev,
                    "first_seen_at": info["first_seen_at"],
                    "last_seen_at": info["last_seen_at"],
                }
            )
            seen[dev] = base[-1]
            added += 1
    return base, added


def process_one(
    r: Any, conv_key: str
) -> Optional[Tuple[int, int, int, List[Dict[str, Any]], Dict[str, Any]]]:
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return None
    merged = load_merged_conversation(r, conv_key)
    if not isinstance(merged, dict):
        return None
    messages = merged.get("messages")
    if not isinstance(messages, list):
        return None
    fallback_ts = (
        _coerce_str(merged.get("updated_at"))
        or _coerce_str(merged.get("created_at"))
        or ""
    )
    scanned = _extract_from_messages(messages, fallback_ts)
    existing = merged.get("mentioned_devices")
    final, added = _merge_into_existing(existing, scanned)
    existing_count = (
        len([x for x in existing if isinstance(x, dict)]) if isinstance(existing, list) else 0
    )
    return added, existing_count, len(scanned), final, merged


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只扫描打印,不写回")
    ap.add_argument("--user", default="", help="可选,仅处理某个 user_id")
    ap.add_argument("--conversation", default="", help="可选,仅处理某个 conversation_id")
    ap.add_argument("--verbose", "-v", action="store_true", help="逐对话打印")
    args = ap.parse_args()

    r = _connect()
    keys = list_conversation_root_keys(r)
    total = 0
    touched = 0
    total_added = 0
    for k in keys:
        ks = k if isinstance(k, str) else _coerce_str(k)
        parsed = parse_conversation_key(ks)
        if not parsed:
            continue
        uid, cid = parsed
        if args.user and uid != args.user:
            continue
        if args.conversation and cid != args.conversation:
            continue
        total += 1
        result = process_one(r, ks)
        if result is None:
            continue
        added, existing_count, scanned_count, final, merged = result
        if args.verbose or added > 0:
            print(
                f"[{ks}] scanned={scanned_count} existing={existing_count} added={added}"
            )
        if added > 0:
            total_added += added
            touched += 1
            if not args.dry_run:
                merged["mentioned_devices"] = final
                save_merged_conversation(r, ks, merged)

    mode = "DRY-RUN" if args.dry_run else "APPLIED"
    print(
        f"\n{mode}: conversations_scanned={total} touched={touched} devices_added={total_added}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

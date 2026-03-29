#!/usr/bin/env python3
"""
Redis 对话数据可选维护（单机已稳定后通常不必再跑）。

- --backfill-messages：根 key 的 JSON 里仍带有 messages 数组、但 message_order 为空时，
  按当前「分条消息」格式写回（见 tools/conversation_redis_store.py）。
- --rewrite-meta：对已具备 message_order 的对话执行 load + save，重写根 meta（清理不应再出现的字段）。

用法（仓库根目录）：
  python3 scripts/conversation_redis_maintenance.py --rewrite-meta
  python3 scripts/conversation_redis_maintenance.py --backfill-messages --dry-run
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import redis  # type: ignore

from tools.conversation_redis_store import (
    load_merged_conversation,
    list_conversation_root_keys,
    message_order_key,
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


def _decode(raw):
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill-messages", action="store_true")
    ap.add_argument("--rewrite-meta", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.backfill_messages and not args.rewrite_meta:
        ap.print_help()
        return 2

    r = _connect()
    keys = list_conversation_root_keys(r)
    n_backfill = 0
    n_rewrite = 0

    for ks in keys:
        parsed = parse_conversation_key(ks)
        if not parsed:
            continue
        uid, cid = parsed

        if args.backfill_messages:
            raw = _decode(r.get(ks))
            if not raw:
                continue
            try:
                blob = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(blob, dict):
                continue
            msgs = blob.get("messages")
            try:
                order_len = int(r.llen(message_order_key(uid, cid)) or 0)
            except Exception:
                order_len = 0
            if isinstance(msgs, list) and len(msgs) > 0 and order_len == 0:
                n_backfill += 1
                if args.dry_run:
                    print(f"[dry-run] backfill messages: {ks} n={len(msgs)}")
                else:
                    save_merged_conversation(r, ks, blob)
                    print(f"backfilled: {ks}")

        if args.rewrite_meta:
            try:
                order_len = int(r.llen(message_order_key(uid, cid)) or 0)
            except Exception:
                order_len = 0
            if order_len == 0:
                continue
            merged = load_merged_conversation(r, ks)
            if not merged:
                continue
            n_rewrite += 1
            if args.dry_run:
                print(f"[dry-run] rewrite meta: {ks}")
            else:
                save_merged_conversation(r, ks, merged)

    if args.backfill_messages:
        print(f"backfill: {'would touch' if args.dry_run else 'done'} {n_backfill} keys")
    if args.rewrite_meta:
        print(f"rewrite-meta: {'would touch' if args.dry_run else 'done'} {n_rewrite} keys")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

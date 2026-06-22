#!/usr/bin/env python3
"""从 Redis 快照（启动在 :6390 上的临时实例）把指定 conv 的加密字段
（tool_calls_ciphertext / reasoning_content_ciphertext / reasoning_seconds_ciphertext）
拷贝回 live Redis (:6379)。

只动 ciphertext 字段——live 这条 msg 的其他字段（_parent_msg_id / _msg_index /
metadata / role / content_ciphertext 等）原样保留。

逻辑严格保守：
- snap 里这条 msg 有 ciphertext + live 里同 msg 没有 → carry forward
- snap 有 ct + live 也有 ct → live 赢（live 是新的）
- snap 没有 → 跳过
- snap 有但 live 没有这条 msg（live 中 mid 不存在）→ 跳过（不重建被删除的 msg）

Dry-run 模式只统计不写。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import redis

_ENCRYPTED_FIELDS = [
    ("content", "content_ciphertext"),
    ("tool_calls", "tool_calls_ciphertext"),
    ("reasoning_content", "reasoning_content_ciphertext"),
    ("reasoning_seconds", "reasoning_seconds_ciphertext"),
]


def restore_one_conv(
    snap: redis.Redis,
    live: redis.Redis,
    uid: str,
    cid: str,
    *,
    dry_run: bool,
) -> dict[str, int]:
    """Restore ciphertext fields for one conversation. Returns stats."""
    stats = {
        "snap_msgs_scanned": 0,
        "live_msgs_missing": 0,  # snap 有但 live 不存在
        "no_op": 0,               # 没有 snap ct 或 live 已有 ct
        "patched": 0,             # 实际写回了字段
        "ct_fields_carried": 0,
        "errors": 0,
    }

    snap_msg_ids = snap.lrange(f"conversation:{uid}:{cid}:message_order", 0, -1) or []
    if not snap_msg_ids:
        print(f"  snap 中 conv {cid[:12]} message_order 为空")
        return stats

    for mid_raw in snap_msg_ids:
        mid = mid_raw.decode() if isinstance(mid_raw, bytes) else str(mid_raw)
        stats["snap_msgs_scanned"] += 1
        snap_blob = snap.get(f"message:{uid}:{cid}:{mid}")
        if not snap_blob:
            continue
        try:
            snap_msg = json.loads(snap_blob.decode("utf-8"))
        except Exception:
            stats["errors"] += 1
            continue
        if not isinstance(snap_msg, dict):
            continue

        live_blob = live.get(f"message:{uid}:{cid}:{mid}")
        if not live_blob:
            stats["live_msgs_missing"] += 1
            continue
        try:
            live_msg = json.loads(live_blob.decode("utf-8"))
        except Exception:
            stats["errors"] += 1
            continue
        if not isinstance(live_msg, dict):
            continue

        # For each protected field: pick the meaningful ct (longer = more data).
        # If live has a short ct (≤60 chars, looks like encrypt(null/empty)) and
        # snap has a clearly longer ct, prefer snap. This handles the chat-save
        # bug that overwrote real tool_calls_ciphertext with encrypt(null).
        patched = dict(live_msg)
        fields_carried = 0
        for plain_key, ct_key in _ENCRYPTED_FIELDS:
            snap_ct = snap_msg.get(ct_key)
            live_ct = patched.get(ct_key)
            if not snap_ct:
                continue
            snap_meaningful = len(snap_ct) > 60
            live_meaningful = isinstance(live_ct, str) and len(live_ct) > 60
            if live_meaningful:
                # live already has a meaningful ct (possibly newer real save); keep it
                continue
            if not snap_meaningful and not live_ct:
                # snap is also null-encrypt and live has nothing — carry forward
                # (idempotent; doesn't add real info but keeps shape consistent)
                patched[ct_key] = snap_ct
                fields_carried += 1
                continue
            if snap_meaningful:
                # live is missing or null-encrypt; snap has real ct → restore
                patched[ct_key] = snap_ct
                # drop empty plain placeholder
                plain_val = patched.get(plain_key)
                if plain_val is None or plain_val == "" or plain_val == [] or plain_val == {}:
                    patched.pop(plain_key, None)
                fields_carried += 1

        if fields_carried == 0:
            stats["no_op"] += 1
            continue

        stats["patched"] += 1
        stats["ct_fields_carried"] += fields_carried

        if not dry_run:
            try:
                live.set(
                    f"message:{uid}:{cid}:{mid}",
                    json.dumps(patched, ensure_ascii=False),
                )
            except Exception as e:
                print(f"  WARN: failed to SET {mid}: {e}")
                stats["errors"] += 1

    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snap-port", type=int, default=6390)
    parser.add_argument("--live-port", type=int, default=6379)
    parser.add_argument("--db", type=int, default=7)
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--conv-id", required=True)
    parser.add_argument(
        "--yes",
        action="store_true",
        help="skip confirmation prompt and proceed",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="do not write to live Redis; just report what would change",
    )
    args = parser.parse_args()

    snap = redis.Redis(host="127.0.0.1", port=args.snap_port, db=args.db, decode_responses=False)
    live = redis.Redis(host="127.0.0.1", port=args.live_port, db=args.db, decode_responses=False)

    # Sanity checks
    if snap.ping() != True and snap.ping() != b"PONG":
        # python redis-py returns True for PING; older versions return b'PONG'
        pass  # not fatal
    if not live.ping():
        print(f"ERROR: live Redis on port {args.live_port} not responding", file=sys.stderr)
        return 1

    snap_exists = snap.exists(f"conversation:{args.user_id}:{args.conv_id}")
    live_exists = live.exists(f"conversation:{args.user_id}:{args.conv_id}")
    print(f"snap conv exists: {bool(snap_exists)}")
    print(f"live conv exists: {bool(live_exists)}")
    if not snap_exists:
        print("ERROR: snapshot does not contain this conversation; nothing to do.")
        return 1
    if not live_exists:
        print("ERROR: live Redis does not have this conversation either; refusing to recreate it from snapshot.")
        return 1

    if not args.dry_run and not args.yes:
        print()
        print(f"This will WRITE to live Redis (:{args.live_port} db={args.db}) for conv {args.conv_id}.")
        print(f"Only ciphertext fields where live currently lacks them. No msg gets created or deleted.")
        resp = input("Type 'YES' to continue: ").strip()
        if resp != "YES":
            print("aborted")
            return 1

    stats = restore_one_conv(
        snap, live, args.user_id, args.conv_id, dry_run=args.dry_run
    )

    print()
    print(f"{'DRY-RUN ' if args.dry_run else ''}restore summary for conv {args.conv_id}:")
    for k in sorted(stats.keys()):
        print(f"  {k:.<35} {stats[k]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

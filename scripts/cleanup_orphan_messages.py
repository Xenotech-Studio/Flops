#!/usr/bin/env python3
"""一次性清理 conv 下所有 orphan message:* keys。

来源：早期 _write_messages 没把 _msg_id 回写到 in-memory msg dict —— chat_stream
一次响应内多次 save 时同一条消息反复发新 id，老 key 全沦为 orphan。已修
（commit bac17b9），但历史 leak 还堆在 redis 里，每个会话几百到上千条不等。

策略：极简清扫——任何 message:{uid}:{cid}:<msg_id> 子键，只要 <msg_id> 不
在 conversation:{uid}:{cid}:message_order 里，就删。

post-fix 之后真正经由 regenerate 截断产生的 orphan 也会被一并删——但本
脚本设计就是一次性清扫历史 leak，跑完之后未来 regenerate 产生的新 orphan
不再触发；想保留它们的话，跑完此脚本就别再跑了。

用法：
  python scripts/cleanup_orphan_messages.py [--dry-run] [--redis-url URL]
                                            [--user USER_ID] [--conv CONV_ID]
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import Optional, Tuple

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_BACKEND = os.path.join(_REPO, "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

import redis  # noqa: E402

from agent.conversation_system.store import (  # noqa: E402
    list_all_message_ids_including_orphans,
    list_conversation_root_keys,
    message_data_key,
    message_order_key,
    parse_conversation_key,
)


def _decode(b) -> str:
    return b.decode("utf-8") if isinstance(b, bytes) else str(b)


def cleanup_one_conv(
    r, conv_key: str, *, dry_run: bool = False
) -> Tuple[int, int, int]:
    """返回 (active, total_keys, deleted_orphans)。"""
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return (0, 0, 0)
    uid, cid = parsed
    order_k = message_order_key(uid, cid)
    active_ids = set(_decode(x) for x in (r.lrange(order_k, 0, -1) or []))
    all_ids = list_all_message_ids_including_orphans(r, uid, cid)
    orphans = [mid for mid in all_ids if mid not in active_ids]
    if not dry_run:
        for mid in orphans:
            r.delete(message_data_key(uid, cid, mid))
    return (len(active_ids), len(all_ids), len(orphans))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--redis-url", default=os.environ.get("FLOPS_DEV_REDIS_URL", "redis://localhost:6379/7"))
    ap.add_argument("--dry-run", action="store_true", help="只统计不删")
    ap.add_argument("--user", help="只清扫该用户的 conv（默认全部）")
    ap.add_argument("--conv", help="只清扫该会话（需配合 --user）")
    args = ap.parse_args()

    r = redis.from_url(args.redis_url, decode_responses=False)
    if args.conv and args.user:
        conv_keys = [f"conversation:{args.user}:{args.conv}"]
    else:
        conv_keys = list_conversation_root_keys(r)
        if args.user:
            conv_keys = [k for k in conv_keys if k.startswith(f"conversation:{args.user}:")]

    print(f"# scanning {len(conv_keys)} conversation(s)")
    total_active = 0
    total_orphans = 0
    convs_with_orphans = 0
    for k in conv_keys:
        active, all_n, orph_n = cleanup_one_conv(r, k, dry_run=args.dry_run)
        if orph_n > 0:
            convs_with_orphans += 1
            print(f"  {k}: active={active} all={all_n} orphans={orph_n}{' [DRY]' if args.dry_run else ' deleted'}")
        total_active += active
        total_orphans += orph_n

    verb = "would delete" if args.dry_run else "deleted"
    print()
    print(f"# total active messages: {total_active}")
    print(f"# total orphan messages {verb}: {total_orphans}")
    print(f"# convs with orphans: {convs_with_orphans} / {len(conv_keys)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

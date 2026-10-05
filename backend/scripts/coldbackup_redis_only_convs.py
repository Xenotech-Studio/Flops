"""冷备份：把「message:* 在 Redis 但 conv 不在 SQLite conversations」的对话完整导出到磁盘。

覆盖 88 条 Redis-only 对话（14 条有 root 的整条对话 + 74 条无 root 的已删残骸）。
每条对话导出：root meta（若有）、message_order、全部 message:* blob、compaction_order、
全部 compaction:* blob。原样 bytes→utf-8，不解密。

「数据只增不丢」的硬保险：UNLINK 删 Redis 前先落这份冷备，确保任何 SQLite 未收录的
Redis 数据都在磁盘留存，可随时恢复。

用法：python3 backend/scripts/coldbackup_redis_only_convs.py --out /home/ubuntu/database/redis_only_backup.jsonl
输出 JSONL：每行一条对话 {cid,user,has_root,root,message_order,messages{mid:blob},compaction_order,compactions{id:blob}}
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
from typing import cast

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))
sys.path.insert(0, os.path.join(_HERE, ".."))

import sqlite3  # noqa: E402
from redis import Redis  # noqa: E402
from infra.redis_types import SyncRedisLike  # noqa: E402


def _d(v: object) -> str | None:
    if v is None:
        return None
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return str(v)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/home/ubuntu/database/redis_only_backup.jsonl.gz")
    ap.add_argument("--sqlite", default=os.getenv("FLOPS_SQLITE_PATH", "/home/ubuntu/database/flops.sqlite"))
    args = ap.parse_args()

    r = cast(SyncRedisLike, Redis(host="localhost", port=6379, db=7, decode_responses=False,
              socket_connect_timeout=5, socket_timeout=15, retry_on_timeout=True))
    d = sqlite3.connect(args.sqlite)
    sq_conv = set(row[0] for row in d.execute("SELECT id FROM conversations"))

    # 收集所有有 message:* 的 (user,cid)，筛出 conv 不在 SQLite 的
    print(f"[{time.strftime('%H:%M:%S')}] scanning message:* to find redis-only convs…")
    seen: dict[tuple[str, str], None] = {}
    for raw in r.scan_iter(match="message:*", count=10000):
        k = _d(raw) or ""
        p = k.split(":")
        if len(p) == 4 and p[2] not in sq_conv:
            seen[(p[1], p[2])] = None
    convs = sorted(seen.keys())
    print(f"  redis-only convs: {len(convs)}")

    opener = gzip.open if args.out.endswith(".gz") else open
    n_msgs = n_comps = n_rooted = 0
    t0 = time.time()
    with opener(args.out, "wt", encoding="utf-8") as f:  # type: ignore[operator]
        for user, cid in convs:
            root = _d(r.get(f"conversation:{user}:{cid}"))
            has_root = root is not None
            if has_root:
                n_rooted += 1
            order = [_d(x) for x in cast(list[object], r.lrange(f"conversation:{user}:{cid}:message_order", 0, -1) or [])]
            # all message:* for this conv
            msgs: dict[str, str] = {}
            for raw in r.scan_iter(match=f"message:{user}:{cid}:*", count=2000):
                mk = _d(raw) or ""
                mid = mk.split(":", 3)[3] if mk.count(":") >= 3 else None
                if mid:
                    val = _d(r.get(raw))
                    if val is not None:
                        msgs[mid] = val
            n_msgs += len(msgs)
            corder = [_d(x) for x in cast(list[object], r.lrange(f"conversation:{user}:{cid}:compaction_order", 0, -1) or [])]
            comps: dict[str, str] = {}
            for raw in r.scan_iter(match=f"compaction:{user}:{cid}:*", count=2000):
                ck = _d(raw) or ""
                comp_id = ck.split(":", 3)[3] if ck.count(":") >= 3 else None
                if comp_id:
                    val = _d(r.get(raw))
                    if val is not None:
                        comps[comp_id] = val
            n_comps += len(comps)
            f.write(json.dumps({
                "cid": cid, "user": user, "has_root": has_root, "root": root,
                "message_order": order, "messages": msgs,
                "compaction_order": corder, "compactions": comps,
            }, ensure_ascii=False) + "\n")

    sz = os.path.getsize(args.out)
    print(f"\n[{time.strftime('%H:%M:%S')}] DONE in {time.time()-t0:.1f}s")
    print(f"  convs backed up : {len(convs)} (rooted={n_rooted}, rootless={len(convs)-n_rooted})")
    print(f"  message blobs   : {n_msgs:,}")
    print(f"  compaction blobs: {n_comps:,}")
    print(f"  output          : {args.out} ({sz/1048576:.1f} MB)")


if __name__ == "__main__":
    main()

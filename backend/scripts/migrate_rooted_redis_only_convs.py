"""把 14 条「有 Redis root 但不在 SQLite」的整条对话迁进 SQLite。

这些是原始 Redis→SQLite 迁移漏掉的对话（fork/dupe 产物，created_at==updated_at）。
产品读路径纯 SQLite，所以它们目前读不到；迁进来后可读 + 成为 SoT 的一部分。

每条对话：
  1. conv root meta → conversations 行（store._hs_double_write_conv，与正常双写同口径）
  2. message_order 里的消息 → is_canonical=1，msg_index=在 order 里的位置（权威序）
  3. 其余 message:*（不在 order 里）→ is_canonical=0（orphan 旧分支）
  4. compaction_order + compaction:* → compactions 行

幂等：conv 已在 SQLite 的消息 (cid,mid) 跳过。仅处理 has_root 的 conv（无 root 的
已删残骸由冷备份 + UNLINK 处理，不在此 resurrect）。

用法：
  python3 backend/scripts/migrate_rooted_redis_only_convs.py --dry-run
  python3 backend/scripts/migrate_rooted_redis_only_convs.py
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, cast

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))
sys.path.insert(0, os.path.join(_HERE, ".."))

from redis import Redis  # noqa: E402
from infra.redis_types import SyncRedisLike  # noqa: E402

from agent.conversation_system.data import conversation as conversation_data  # noqa: E402
from agent.conversation_system.data import message as message_data  # noqa: E402
from agent.conversation_system.data import compaction as compaction_data  # noqa: E402
from agent.conversation_system.store import (  # noqa: E402
    _hs_double_write_conv,     # pyright: ignore[reportPrivateUsage]
    _hs_double_write_comp,     # pyright: ignore[reportPrivateUsage]
    _coerce_text_for_sqlite,   # pyright: ignore[reportPrivateUsage]
    _parse_iso_or_pass,        # pyright: ignore[reportPrivateUsage]
)
from infra.sqlite import get_conn  # noqa: E402


def _d(v: object) -> str | None:
    if v is None:
        return None
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return str(v)


def _msg_row(blob: dict[str, Any], user: str, cid: str, mid: str, msg_index: int, is_canonical: int) -> dict[str, Any] | None:
    m = dict(blob)
    m["conversation_id"] = cid
    m["user_id"] = user
    m["_msg_id"] = mid
    if not isinstance(m.get("role"), str) or not m["role"]:
        return None
    m["_msg_index"] = msg_index
    for fld in ("content", "reasoning_content"):
        m[fld] = _coerce_text_for_sqlite(m.get(fld))
    ca = m.get("created_at")
    if isinstance(ca, str):
        p = _parse_iso_or_pass(ca)
        m["created_at"] = p if p is not None else None
        if m["created_at"] is None:
            m.pop("created_at", None)
    elif isinstance(ca, bool):
        m.pop("created_at", None)
    m["is_canonical"] = is_canonical
    return m


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conversation_data.init_schema()
    message_data.init_schema()
    compaction_data.init_schema()

    r = cast(SyncRedisLike, Redis(host="localhost", port=6379, db=7, decode_responses=False,
              socket_connect_timeout=5, socket_timeout=15, retry_on_timeout=True))
    d = get_conn()
    sq_conv = set(row[0] for row in d.execute("SELECT id FROM conversations"))

    # find rooted redis-only convs
    seen: dict[tuple[str, str], None] = {}
    for raw in r.scan_iter(match="message:*", count=10000):
        k = _d(raw) or ""
        p = k.split(":")
        if len(p) == 4 and p[2] not in sq_conv:
            seen[(p[1], p[2])] = None
    rooted = [(u, c) for (u, c) in sorted(seen) if r.exists(f"conversation:{u}:{c}")]
    print(f"rooted redis-only convs to migrate: {len(rooted)}")

    tot_conv = tot_canon = tot_orphan = tot_comp = tot_norole = 0
    t0 = time.time()
    for user, cid in rooted:
        root_raw = _d(r.get(f"conversation:{user}:{cid}"))
        if not root_raw:
            continue
        try:
            root = json.loads(root_raw)
        except Exception:
            print(f"  SKIP {user}/{cid}: root not JSON")
            continue
        order = [_d(x) for x in cast(list[object], r.lrange(f"conversation:{user}:{cid}:message_order", 0, -1) or [])]
        order = [m for m in order if m]
        order_set = set(order)
        # all message:* mids for this conv
        all_mids: list[str] = []
        for raw in r.scan_iter(match=f"message:{user}:{cid}:*", count=2000):
            mk = _d(raw) or ""
            if mk.count(":") >= 3:
                all_mids.append(mk.split(":", 3)[3])
        orphan_mids = [m for m in all_mids if m not in order_set]
        _ncomp = int(r.llen(f"conversation:{user}:{cid}:compaction_order") or 0)
        print(f"  {user}/{cid[:12]} msg_count(meta)={root.get('message_count')} order={len(order)} orphans={len(orphan_mids)} comps={_ncomp}")
        if args.dry_run:
            tot_conv += 1
            tot_canon += len(order)
            tot_orphan += len(orphan_mids)
            continue
        # 1. conv row
        _hs_double_write_conv(user, cid, root)
        tot_conv += 1
        # 2. canonical (message_order order → msg_index = position)
        for i, mid in enumerate(order):
            b = _d(r.get(f"message:{user}:{cid}:{mid}"))
            if not b:
                continue
            try:
                blob = json.loads(b)
            except Exception:
                continue
            row = _msg_row(blob, user, cid, mid, i, 1)
            if row is None:
                tot_norole += 1
                continue
            message_data.save_message(row)
            tot_canon += 1
        # 3. orphans → is_canonical=0 (msg_index from blob or 0)
        for mid in orphan_mids:
            b = _d(r.get(f"message:{user}:{cid}:{mid}"))
            if not b:
                continue
            try:
                blob = json.loads(b)
            except Exception:
                continue
            bi = blob.get("_msg_index")
            idx = bi if isinstance(bi, int) and not isinstance(bi, bool) else 0
            row = _msg_row(blob, user, cid, mid, idx, 0)
            if row is None:
                tot_norole += 1
                continue
            message_data.save_message(row)
            tot_orphan += 1
        # 4. compactions
        corder = [_d(x) for x in cast(list[object], r.lrange(f"conversation:{user}:{cid}:compaction_order", 0, -1) or [])]
        for comp_id in [c for c in corder if c]:
            cb = _d(r.get(f"compaction:{user}:{cid}:{comp_id}"))
            if not cb:
                continue
            try:
                summary = json.loads(cb)
            except Exception:
                continue
            _hs_double_write_comp(cid, summary)
            tot_comp += 1

    print(f"\n[{time.strftime('%H:%M:%S')}] DONE in {time.time()-t0:.1f}s")
    print(f"  convs migrated     : {tot_conv}")
    print(f"  canonical messages : {tot_canon}")
    print(f"  orphan messages    : {tot_orphan}")
    print(f"  compactions        : {tot_comp}")
    print(f"  skipped (no role)  : {tot_norole}")
    if args.dry_run:
        print("  (dry-run: nothing written)")


if __name__ == "__main__":
    main()

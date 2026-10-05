"""一次性回填：把 Redis 现存的 orphan 旧版本消息灌进 SQLite（is_canonical=0）。

背景：regenerate/截断丢弃的旧版本消息（orphan）历史上只删了 Redis `message_order`
里的引用、`message:*` 子键永久保留，而 SQLite 侧 `_hs_trim_orphan_msgs` 把它们删了。
is_canonical 改造后 SQLite 要成为**全量** source of truth（含 orphan），Redis 才能降为纯缓存。
本脚本把 Redis 里「SQLite 没有的」message 行补进 SQLite，标 is_canonical=0，原样存密文、
msg_id/parent/msg_index 不变、不重新加密。

幂等/可重入：已在 SQLite 的 (conv,msg_id) 跳过；回填后的 orphan 下次扫描即被视为已存在。
可中断：逐条提交（save_message 各自事务），中断后重跑从未完成处继续。

用法：
  python3 backend/scripts/backfill_orphans_to_sqlite.py --dry-run          # 只统计，不写
  python3 backend/scripts/backfill_orphans_to_sqlite.py                    # 全量回填
  python3 backend/scripts/backfill_orphans_to_sqlite.py --user steven      # 限定用户
  python3 backend/scripts/backfill_orphans_to_sqlite.py --limit 1000       # 最多回填 N 条（冒烟）

依赖 repo-root 在 sys.path（config.py）。SQLite 路径取 FLOPS_SQLITE_PATH 或 config 默认。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, cast

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))  # repo root: config.py
sys.path.insert(0, os.path.join(_HERE, ".."))         # backend/

from redis import Redis  # noqa: E402
from infra.redis_types import SyncRedisLike  # noqa: E402

from agent.conversation_system.data import conversation as conversation_data  # noqa: E402
from agent.conversation_system.data import message as message_data  # noqa: E402
from agent.conversation_system.data import compaction as compaction_data  # noqa: E402
from agent.conversation_system.store import (  # noqa: E402
    _coerce_text_for_sqlite,  # pyright: ignore[reportPrivateUsage]
    _parse_iso_or_pass,       # pyright: ignore[reportPrivateUsage]
)
from infra.sqlite import get_conn  # noqa: E402


def _decode(v: object) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return str(v)


def _map_blob_to_row(blob: dict[str, Any], user: str, cid: str, mid: str) -> dict[str, Any] | None:
    """Redis message blob → save_message 入参（镜像 store._hs_double_write_msg），标 orphan。"""
    m = dict(blob)
    m["conversation_id"] = cid
    m["user_id"] = user
    if not isinstance(m.get("_msg_id"), str) or not m["_msg_id"]:
        m["_msg_id"] = mid
    if not isinstance(m.get("role"), str) or not m["role"]:
        return None  # role NOT NULL — 无法入库
    mi = m.get("_msg_index")
    if not isinstance(mi, int) or isinstance(mi, bool):
        m["_msg_index"] = 0  # orphan 位置无意义（不参与 canonical 读、部分唯一索引不约束）
    for fld in ("content", "reasoning_content"):
        m[fld] = _coerce_text_for_sqlite(m.get(fld))
    ca = m.get("created_at")
    if isinstance(ca, str):
        parsed = _parse_iso_or_pass(ca)
        if parsed is not None:
            m["created_at"] = parsed
        else:
            m.pop("created_at", None)
    elif isinstance(ca, bool):
        m.pop("created_at", None)
    m["is_canonical"] = 0
    return m


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--user", default=None, help="只处理该 user_id")
    ap.add_argument("--limit", type=int, default=0, help="最多回填 N 条（0=不限）")
    args = ap.parse_args()

    if not args.dry_run:
        # init_schema 会跑 ALTER/索引迁移——dry-run 保持纯只读，不碰 schema。
        conversation_data.init_schema()
        message_data.init_schema()
        compaction_data.init_schema()

    r = cast(SyncRedisLike, Redis(host="localhost", port=6379, db=7, decode_responses=False,
              socket_connect_timeout=5, socket_timeout=15, retry_on_timeout=True))

    print(f"[{time.strftime('%H:%M:%S')}] loading SQLite (conversation_id,msg_id) set …")
    have: set[tuple[str, str]] = set(
        (row[0], row[1]) for row in get_conn().execute("SELECT conversation_id, msg_id FROM messages")
    )
    conv_ids: set[str] = set(row[0] for row in get_conn().execute("SELECT id FROM conversations"))
    print(f"  SQLite message rows: {len(have):,}  conversations: {len(conv_ids):,}")

    pattern = f"message:{args.user}:*" if args.user else "message:*"
    scanned = orphans = backfilled = skipped_norole = skipped_badkey = skipped_noconv = errors = 0
    noconv_cids: set[str] = set()
    t0 = time.time()
    for raw_key in r.scan_iter(match=pattern, count=5000):
        scanned += 1
        key = _decode(raw_key)
        parts = key.split(":")
        if len(parts) != 4:
            skipped_badkey += 1
            continue
        _, user, cid, mid = parts
        if (cid, mid) in have:
            continue  # 已在 SQLite（canonical 或已回填）
        if cid not in conv_ids:
            # conv 根本不在 SQLite conversations 表——这是整条对话只活在 Redis 的
            # 「迁移遗漏」缺口（见报告：14 条 fork/dupe 产物）。回填单条 message 会撞
            # FK。这类需要整条对话迁移（conv 根 + canonical + orphan），本脚本不处理，
            # 显式跳过并登记，交由整条对话迁移专项处理。
            skipped_noconv += 1
            noconv_cids.add(f"{user}/{cid}")
            continue
        orphans += 1
        if args.dry_run:
            if orphans <= 3:
                print(f"  [dry-run] orphan: user={user} cid={cid} mid={mid}")
            continue
        try:
            rawv = r.get(raw_key)
            if not rawv:
                continue
            blob = json.loads(_decode(rawv))
            if not isinstance(blob, dict):
                continue
            row = _map_blob_to_row(cast(dict[str, Any], blob), user, cid, mid)
            if row is None:
                skipped_norole += 1
                continue
            message_data.save_message(row)
            have.add((cid, mid))
            backfilled += 1
            if args.limit and backfilled >= args.limit:
                print(f"  reached --limit {args.limit}, stopping")
                break
        except Exception as e:  # noqa: BLE001
            errors += 1
            if errors <= 10:
                print(f"  ERROR user={user} cid={cid} mid={mid}: {e}")
        if backfilled and backfilled % 2000 == 0:
            print(f"  [{time.strftime('%H:%M:%S')}] backfilled {backfilled:,} (scanned {scanned:,}, {backfilled/(time.time()-t0):.0f}/s)")

    dt = time.time() - t0
    print(f"\n[{time.strftime('%H:%M:%S')}] DONE in {dt:.1f}s")
    print(f"  scanned message:* keys        : {scanned:,}")
    print(f"  true orphans (conv in SQLite) : {orphans:,}")
    print(f"  backfilled                    : {backfilled:,}")
    print(f"  skipped (conv absent from SQLite, Redis-only convs): {skipped_noconv:,} msgs in {len(noconv_cids)} convs")
    print(f"  skipped (no role)             : {skipped_norole:,}")
    print(f"  skipped (bad key fmt)         : {skipped_badkey:,}")
    print(f"  errors                        : {errors:,}")
    if noconv_cids:
        print("  Redis-only convs (need whole-conv migration):")
        for c in sorted(noconv_cids):
            print(f"    - {c}")
    if args.dry_run:
        print("  (dry-run: nothing written)")


if __name__ == "__main__":
    main()

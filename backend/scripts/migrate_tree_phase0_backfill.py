#!/usr/bin/env python3
"""Phase 0 树迁移回填（见 conversation_system/MESSAGE_TREE_MIGRATION_DESIGN.md）。

为每个对话回填两项，使「从 leaf 沿 parent 回溯」**精确等于**当前线上读（ORDER BY msg_index）：
  1. seq      —— 镜像 msg_index（单调创建序；后续阶段切真计数器）。只填空。
  2. parent_msg_id —— **重写**为按 (msg_index, created_at, rowid) 排序的前一条；首条为 NULL（根）。
     必须重写而非只填空：旧写路径留下的 parent 值不权威、且在 regenerate 后形成多 leaf / 断链
     （实测大对话有 3~11 条 orphan tip），只填空无法保证 tree≡linear。canonical 真相 = 当前 msg_index 序。

不动 leaf_msg_id（Phase 1 影子读按 max-seq 现算，避免写路径还没维护时留下陈旧指针）。
不动 uniq_msg_canonical_pos / msg_index / 内容。零可见历史变更：tree 被刻成与现读完全一致（含既有 orphan，
留给后续单独的 orphan 清理 pass，不在结构迁移里顺手改可见历史）。

按对话分小事务跑，避免对线上 WAL 库长时间持写锁。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

DB_PATH = os.environ.get("FLOPS_SQLITE_PATH", "/home/ubuntu/database/flops.sqlite")


def main() -> int:
    dry = "--dry-run" in sys.argv
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")

    conv_ids = [r[0] for r in conn.execute(
        "SELECT DISTINCT conversation_id FROM messages"
    ).fetchall()]
    total_convs = len(conv_ids)
    print(f"[phase0-backfill] DB={DB_PATH} convs={total_convs} dry_run={dry}")

    seq_filled = 0
    parent_filled = 0
    t0 = time.time()
    for n, cid in enumerate(conv_ids, 1):
        rows = conn.execute(
            "SELECT msg_id, msg_index, parent_msg_id, seq "
            "FROM messages WHERE conversation_id = ? "
            "ORDER BY msg_index ASC, created_at ASC, rowid ASC",
            (cid,),
        ).fetchall()
        seq_updates: list[tuple[int, str, str]] = []
        parent_updates: list[tuple[str, str, str]] = []
        prev_id: str | None = None
        for r in rows:
            mid = r["msg_id"]
            if r["seq"] is None:
                seq_updates.append((r["msg_index"], cid, mid))
            # parent **重写**为线性前驱（prev_id），首条为 NULL。只在与现值不同时发更新（幂等、省写）。
            want_parent = prev_id  # None for the first (root) row
            if r["parent_msg_id"] != want_parent:
                parent_updates.append((want_parent, cid, mid))
            prev_id = mid

        if not seq_updates and not parent_updates:
            continue
        if dry:
            seq_filled += len(seq_updates)
            parent_filled += len(parent_updates)
            continue
        try:
            conn.execute("BEGIN")
            if seq_updates:
                conn.executemany(
                    "UPDATE messages SET seq = ? WHERE conversation_id = ? AND msg_id = ?",
                    seq_updates,
                )
            if parent_updates:
                conn.executemany(
                    "UPDATE messages SET parent_msg_id = ? WHERE conversation_id = ? AND msg_id = ?",
                    parent_updates,
                )
            conn.execute("COMMIT")
        except Exception as e:
            conn.execute("ROLLBACK")
            print(f"  ! conv {cid[:12]} failed: {e}")
            continue
        seq_filled += len(seq_updates)
        parent_filled += len(parent_updates)
        if n % 100 == 0:
            print(f"  ..{n}/{total_convs} convs  seq+={seq_filled} parent+={parent_filled}  {time.time()-t0:.1f}s")

    print(f"[phase0-backfill] done: seq_filled={seq_filled} parent_filled={parent_filled} in {time.time()-t0:.1f}s")

    # 校验：回填后还有多少非根空 parent（应为 0）、多少空 seq（应为 0）
    rem_parent = conn.execute(
        "SELECT count(*) FROM messages WHERE parent_msg_id IS NULL AND msg_index > 0"
    ).fetchone()[0]
    rem_seq = conn.execute("SELECT count(*) FROM messages WHERE seq IS NULL").fetchone()[0]
    print(f"[phase0-backfill] remaining: parent_null_nonroot={rem_parent} seq_null={rem_seq}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

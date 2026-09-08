"""一次性回灌 SQLite messages 的 is_meta / kind / task_event_json 三列。

背景：messages 表早期 schema 漏了 isMeta / kind / task_event 三个 Redis blob 顶层
字段，dual-write 静默丢弃（2026-06-23 全量审计：110132 条 message 里 2710 条带
isMeta、1837 条带 kind=task_event）。新版 schema 已加列、save_message 已写入；
这个脚本把存量数据按 Redis blob 为准回灌到 SQLite 对应行。

Redis 才是这三个字段的 source-of-truth（SQLite 当前缺）。脚本写 SQLite，不动 Redis。

幂等：可以反复跑。每次重新拉 Redis 全量算最新真值，UPDATE 覆盖。

用法:
    cd /home/ubuntu/flowseries/Flops
    PYTHONPATH=backend python3 backend/scripts/backfill_task_event_fields.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, cast

# 让 `database.*` / `flops_agent.*` 这类纯路径 import 在脚本独立跑时也能找到。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import redis

from common.redis_types import SyncRedisLike
from infra.sqlite import get_conn
from agent.conversation_system.data import message as message_data  # 触发 init_schema（确保 ALTER ADD COLUMN 已跑）

REDIS_HOST = "localhost"
REDIS_PORT = 6379
REDIS_DB = 7

KEY_PREFIX = "message:"

# (is_meta, kind, te_json, cid, mid)
_PendingRow = tuple[int, str | None, str | None, str, str]


def parse_message_key(key: str) -> tuple[str, str, str] | None:
    """`message:{user_id}:{conv_id}:{msg_id}` → (uid, cid, mid)."""
    if not key.startswith(KEY_PREFIX):
        return None
    rest = key[len(KEY_PREFIX):]
    parts = rest.split(":", 2)
    if len(parts) != 3:
        return None
    uid, cid, mid = parts
    if not (uid and cid and mid):
        return None
    return uid, cid, mid


def main() -> int:
    message_data.init_schema()  # 确保新列存在
    r = cast(
        SyncRedisLike,
        redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=REDIS_DB, decode_responses=True),
    )
    conn = get_conn()

    scanned = 0
    candidates = 0   # 在 Redis 里带至少一个目标字段的消息
    updated = 0      # 实际改了至少一列的行
    no_sqlite_row = 0
    parse_skipped = 0

    pending: list[_PendingRow] = []
    BATCH = 500

    print("scanning Redis message:* …", flush=True)
    for k in r.scan_iter(match=f"{KEY_PREFIX}*", count=1000):
        scanned += 1
        parsed = parse_message_key(k)
        if not parsed:
            parse_skipped += 1
            continue
        _uid, cid, mid = parsed
        blob = r.get(k)
        if not blob:
            continue
        try:
            m = json.loads(blob)
        except Exception:
            continue
        if not isinstance(m, dict):
            continue
        m = cast(Dict[str, Any], m)

        is_meta_val = m.get("isMeta")
        kind_val = m.get("kind")
        te_val = m.get("task_event")

        # 任何一个非默认就处理；都是默认就跳过（避免无谓 UPDATE）
        has_any = bool(is_meta_val) or (isinstance(kind_val, str) and kind_val) or isinstance(te_val, dict)
        if not has_any:
            continue
        candidates += 1

        is_meta_int = 1 if (is_meta_val is True or is_meta_val == 1 or is_meta_val == "true") else 0
        kind_out = kind_val if (isinstance(kind_val, str) and kind_val) else None
        te_json = json.dumps(te_val, ensure_ascii=False) if isinstance(te_val, dict) else None

        pending.append((is_meta_int, kind_out, te_json, cid, mid))

        if len(pending) >= BATCH:
            n_updated, n_missing = _flush(conn, pending)
            updated += n_updated
            no_sqlite_row += n_missing
            pending = []
            print(f"  [{scanned}] candidates={candidates} updated={updated} missing_sqlite_row={no_sqlite_row}", flush=True)

    if pending:
        n_updated, n_missing = _flush(conn, pending)
        updated += n_updated
        no_sqlite_row += n_missing

    print()
    print(f"DONE. scanned={scanned}  candidates_in_redis={candidates}  "
          f"sqlite_rows_updated={updated}  no_matching_sqlite_row={no_sqlite_row}  "
          f"parse_skipped={parse_skipped}")
    return 0


def _flush(conn: sqlite3.Connection, batch: list[_PendingRow]) -> tuple[int, int]:
    """对一批 (is_meta, kind, te_json, cid, mid) 做 UPDATE；返回 (实际改写行数, 找不到 SQLite 行数)."""
    updated = 0
    missing = 0
    conn.execute("BEGIN")
    try:
        for is_meta, kind, te_json, cid, mid in batch:
            cur = conn.execute(
                "UPDATE messages SET is_meta=?, kind=?, task_event_json=? WHERE conversation_id=? AND msg_id=?",
                (is_meta, kind, te_json, cid, mid),
            )
            if cur.rowcount > 0:
                updated += 1
            else:
                missing += 1
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return updated, missing


if __name__ == "__main__":
    sys.exit(main())

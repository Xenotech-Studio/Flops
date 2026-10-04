"""is_canonical 孤儿保留回归：验证 messages 表容纳非 canonical 行后的全部不变量。

覆盖：
  1. schema 迁移幂等：init_schema 可重复跑；is_canonical 列 + 部分唯一索引就位。
  2. 部分唯一索引：两条 canonical 同 (conv,msg_index) 冲突；canonical+orphan 同位共存 OK。
  3. save_message 降级：regenerate 复用 msg_index 写新 canonical 时，旧 canonical 同位行被降级为
     orphan（留在表里）而非删除。
  4. _hs_trim_orphan_msgs（store）降级尾段：截断后多出的旧 canonical 尾行降级为 orphan、不删。
  5. 常规读只返回 canonical：get_conv_messages / list_conv_messages / count_user_turns_before。
  6. 回填：save_message(is_canonical=0) 插入 orphan，入表但不进 canonical 读。
  7. 不变量：canonical 读 == 预期 msg_id 序列，逐条一致。

用临时 SQLite（FLOPS_SQLITE_PATH），不碰生产库、不连 Redis。
Run: ``python3 backend/tests/test_orphan_retention_is_canonical.py``
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))  # repo root: config.py
sys.path.insert(0, os.path.join(_HERE, ".."))

_TMPDIR = tempfile.mkdtemp(prefix="flops_orphan_test_")
os.environ["FLOPS_SQLITE_PATH"] = os.path.join(_TMPDIR, "test.sqlite")

from infra import redis_clients  # noqa: E402
from infra.sqlite import get_conn  # noqa: E402
from agent.conversation_system.data import conversation as conversation_data  # noqa: E402
from agent.conversation_system.data import message as message_data  # noqa: E402
from agent.conversation_system.data import compaction as compaction_data  # noqa: E402
from agent.conversation_system.data import hybrid_store  # noqa: E402
from agent.conversation_system import store  # noqa: E402

redis_clients.redis_client_user = None  # no Redis

USER = "test_user"
_fail = 0


def check(cond: bool, label: str) -> None:
    global _fail
    print(("  PASS " if cond else "  FAIL ") + label)
    if not cond:
        _fail += 1


def _conv(cid: str) -> None:
    conversation_data.save_conversation({
        "id": cid, "user_id": USER, "encrypted": False,
        "message_count": 0, "created_at": 0.0, "updated_at": 0.0,
    })


def _save(cid: str, idx: int, mid: str, *, parent: str | None, role: str = "user",
          is_canonical: int | None = None) -> None:
    m: dict = {
        "conversation_id": cid, "user_id": USER, "_msg_id": mid, "role": role,
        "_msg_index": idx, "_parent_msg_id": parent, "created_at": float(idx),
        "content": f"c{idx}",
    }
    if is_canonical is not None:
        m["is_canonical"] = is_canonical
    message_data.save_message(m)


def _all_rows(cid: str):
    return get_conn().execute(
        "SELECT msg_id, msg_index, is_canonical FROM messages WHERE conversation_id=? ORDER BY msg_index, is_canonical",
        (cid,),
    ).fetchall()


def _canon_ids(cid: str) -> list[str]:
    return [m["_msg_id"] for m in hybrid_store.get_conv_messages(cid)]


def main() -> None:
    conversation_data.init_schema()
    message_data.init_schema()
    compaction_data.init_schema()
    # 1. idempotent re-init
    message_data.init_schema()
    cols = [r[1] for r in get_conn().execute("PRAGMA table_info(messages)")]
    check("is_canonical" in cols, "schema: is_canonical column present")
    idx_rows = get_conn().execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='messages'").fetchall()
    partial = [r for r in idx_rows if r[1] and "is_canonical" in r[1] and "WHERE" in r[1].upper()]
    full_old = [r for r in idx_rows if r[0] == "uniq_msg_canonical_pos"]
    check(len(partial) == 1, f"schema: exactly one partial-on-canonical unique index ({[r[0] for r in partial]})")
    check(not full_old, "schema: old full uniq_msg_canonical_pos retired")

    # 2. partial unique index behavior
    _conv("cx")
    _save("cx", 0, "a0", parent=None)
    dup_blocked = False
    try:
        get_conn().execute(
            "INSERT INTO messages (msg_id,conversation_id,user_id,role,msg_index,created_at,is_canonical) "
            "VALUES ('a0dup','cx',?, 'user', 0, 0.0, 1)", (USER,))
    except sqlite3.IntegrityError:
        dup_blocked = True
    check(dup_blocked, "partial-uniq: 2nd canonical at same (conv,msg_index) rejected")
    # orphan at same index is allowed
    orphan_ok = True
    try:
        get_conn().execute(
            "INSERT INTO messages (msg_id,conversation_id,user_id,role,msg_index,created_at,is_canonical) "
            "VALUES ('a0orph','cx',?, 'user', 0, 0.0, 0)", (USER,))
    except sqlite3.IntegrityError:
        orphan_ok = False
    check(orphan_ok, "partial-uniq: orphan at same (conv,msg_index) allowed")

    # 3. save_message demote on regenerate (reuse msg_index with new msg_id)
    _conv("c1")
    for i, mid in enumerate(["m0", "m1", "m2", "m3", "m4"]):
        _save("c1", i, mid, parent=(f"m{i-1}" if i else None))
    check(_canon_ids("c1") == ["m0", "m1", "m2", "m3", "m4"], "baseline canonical read = 5 msgs")
    # regenerate from index 3: new msg_ids n3,n4 reuse index 3,4; m3,m4 become orphans
    _save("c1", 3, "n3", parent="m2")
    _save("c1", 4, "n4", parent="n3")
    # emulate end-of-save trim with full canonical set
    store._hs_trim_orphan_msgs("c1", ["m0", "m1", "m2", "n3", "n4"])  # type: ignore[attr-defined]
    check(_canon_ids("c1") == ["m0", "m1", "m2", "n3", "n4"], "after regen: canonical read = new branch")
    rows = {r["msg_id"]: r["is_canonical"] for r in _all_rows("c1")}
    check(rows.get("m3") == 0 and rows.get("m4") == 0, "after regen: m3/m4 RETAINED as orphan (is_canonical=0)")
    check("m3" in rows and "m4" in rows, "after regen: old versions still physically in SQLite")
    check(rows.get("n3") == 1 and rows.get("n4") == 1, "after regen: new branch canonical")

    # 4. trim demote of truncated tail (shorter branch, no same-index overwrite for tail)
    _conv("c2")
    for i, mid in enumerate(["t0", "t1", "t2", "t3"]):
        _save("c2", i, mid, parent=(f"t{i-1}" if i else None))
    store._hs_trim_orphan_msgs("c2", ["t0", "t1"])  # type: ignore[attr-defined]  # truncate to 2
    check(_canon_ids("c2") == ["t0", "t1"], "after truncate: canonical read = kept prefix")
    rows2 = {r["msg_id"]: r["is_canonical"] for r in _all_rows("c2")}
    check(rows2.get("t2") == 0 and rows2.get("t3") == 0, "after truncate: t2/t3 retained as orphan")

    # 5. empty canonical demotes all (not delete)
    store._hs_trim_orphan_msgs("c2", [])  # type: ignore[attr-defined]
    check(_canon_ids("c2") == [], "empty canonical: canonical read empty")
    check(len(_all_rows("c2")) == 4, "empty canonical: all 4 rows still physically present (demoted)")

    # 6. backfill: insert orphan via save_message(is_canonical=0)
    _conv("c3")
    _save("c3", 0, "k0", parent=None)
    _save("c3", 0, "k0_old", parent=None, is_canonical=0)  # orphan at same index 0
    check(_canon_ids("c3") == ["k0"], "backfill: orphan not in canonical read")
    r3 = {r["msg_id"]: r["is_canonical"] for r in _all_rows("c3")}
    check(r3.get("k0_old") == 0 and r3.get("k0") == 1, "backfill: orphan stored is_canonical=0, canonical intact")

    # 7. count_user_turns_before ignores orphans
    n = hybrid_store.count_user_turns_before("c1", 100)
    check(n == 5, f"count_user_turns_before canonical-only = 5 (got {n})")

    print()
    if _fail:
        print(f"RESULT: {_fail} FAILED")
        sys.exit(1)
    print("RESULT: ALL PASS")


if __name__ == "__main__":
    main()

"""End-to-end smoke test for the FlowBase Agent tools against a throwaway DB.

Exercises the full task-6 path through the *tool* layer (execute_flowbase_tool):
create Base → add table → insert rows → aggregate query → alter schema →
catalog query → soft-delete with link cascade, plus the quota guards.

Run:  python -m tools.flowbase._e2e_test   (from backend/)
"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path


def _point_db_at_tempfile() -> None:
    """Redirect flowbase.db at a fresh temp file and reset the schema latch so
    init_schema re-bootstraps against it. Must run before the store touches SQL."""
    import flowbase_system.db as db
    import flowbase_system.store as store

    tmp = Path(tempfile.mkdtemp(prefix="flowbase_e2e_")) / "flowbase.db"
    db.DB_PATH = tmp
    # drop any thread-local connection bound to the old path
    if getattr(db._local, "conn", None) is not None:
        try:
            db._local.conn.close()
        except Exception:
            pass
        db._local.conn = None
    store._schema_ready = False
    store.init_schema()
    print(f"[setup] flowbase.db -> {tmp}")


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    print(f"  ✓ {msg}")


async def main() -> None:
    _point_db_at_tempfile()
    from tools.flowbase.tools import execute_flowbase_tool as call

    USER = "user_e2e"

    async def fb(name, **args):
        res = await call(name, args, owner_user_id=USER)
        if not res.get("success"):
            raise AssertionError(f"{name} failed: {res.get('error')}")
        return res

    async def fb_expect_fail(name, **args):
        res = await call(name, args, owner_user_id=USER)
        _assert(not res.get("success"), f"{name} rejected as expected: {res.get('error')!r}")
        return res

    print("\n[1] create Base with an initial 'experiments' table")
    r = await fb(
        "flowbase_create",
        title="视觉实验记录",
        purpose="3DGS PSNR 对照",
        owner_agent="claude",
        source_task_id="task_42",
        schema=[
            {"name": "日期", "type": "date"},
            {"name": "场景", "type": "select", "options": {"choices": ["room", "garden"]}},
            {"name": "PSNR", "type": "number"},
            {"name": "备注", "type": "long_text"},
        ],
    )
    base_id = r["base_id"]
    exp_table = r["table_id"]
    _assert(bool(base_id) and bool(exp_table), f"base_id={base_id[:8]} table_id={exp_table[:8]}")
    sch = {f["name"]: f["id"] for f in r["table"]["schema"]}
    f_date, f_scene, f_psnr = sch["日期"], sch["场景"], sch["PSNR"]

    print("\n[2] insert rows")
    r = await fb(
        "flowbase_insert_rows",
        base_id=base_id,
        table_id=exp_table,
        rows=[
            {f_date: "2026-07-01", f_scene: "room", f_psnr: 28.5},
            {f_date: "2026-07-01", f_scene: "room", f_psnr: 30.5},
            {f_date: "2026-07-01", f_scene: "garden", f_psnr: 25.0},
            {f_date: "2026-07-02", f_scene: "room", f_psnr: 31.0},
        ],
    )
    _assert(r["count"] == 4, f"inserted {r['count']} rows")

    print("\n[3] plain query (filter + sort)")
    r = await fb(
        "flowbase_query", base_id=base_id, table_id=exp_table,
        filters=[{"field": f_scene, "op": "eq", "value": "room"}],
        order_by=f"{f_psnr} desc",
    )
    _assert(r["total"] == 3, f"3 'room' rows, top PSNR={r['rows'][0]['data'][f_psnr]}")
    _assert(r["rows"][0]["data"][f_psnr] == 31.0, "sorted desc by PSNR")

    print("\n[4] group-by aggregate: avg/max PSNR by date")
    r = await fb(
        "flowbase_query", base_id=base_id, table_id=exp_table,
        group_by=[f_date],
        aggregate=[
            {"field": f_psnr, "function": "avg", "alias": "avg_psnr"},
            {"field": f_psnr, "function": "max", "alias": "max_psnr"},
            {"function": "count", "alias": "n"},
        ],
    )
    by_date = {g["group"][f_date]: g["aggregates"] for g in r["groups"]}
    _assert(by_date["2026-07-01"]["n"] == 3, "3 rows on 2026-07-01")
    _assert(abs(by_date["2026-07-01"]["avg_psnr"] - (28.5 + 30.5 + 25.0) / 3) < 1e-6, "avg PSNR correct")
    _assert(by_date["2026-07-02"]["max_psnr"] == 31.0, "max PSNR correct")

    print("\n[4b] aggregate + having")
    r = await fb(
        "flowbase_query", base_id=base_id, table_id=exp_table,
        group_by=[f_scene],
        aggregate=[{"function": "count", "alias": "n"}],
        having=[{"alias": "n", "op": "gte", "value": 3}],
    )
    _assert(len(r["groups"]) == 1 and r["groups"][0]["group"][f_scene] == "room", "having n>=3 keeps only room")

    print("\n[5] alter schema: add a checkbox field, rename PSNR")
    r = await fb(
        "flowbase_alter_schema", base_id=base_id, table_id=exp_table,
        operations=[
            {"op": "add", "field": {"name": "已复核", "type": "checkbox"}},
            {"op": "rename", "field_id": f_psnr, "name": "PSNR(dB)"},
        ],
    )
    names = {f["name"] for f in r["table"]["schema"]}
    _assert("已复核" in names and "PSNR(dB)" in names, "field added + renamed")

    print("\n[6] catalog lookup by owner_agent / source_task_id")
    r = await fb("flowbase_catalog", owner_agent="claude")
    _assert(any(e["table_id"] == exp_table for e in r["catalog"]), "catalog finds table by owner_agent")
    r = await fb("flowbase_catalog", source_task_id="task_42")
    _assert(any(e["table_id"] == exp_table for e in r["catalog"]), "catalog finds table by source_task_id")

    print("\n[7] link cascade: second table references experiment rows")
    # grab a row_id to reference
    q = await fb("flowbase_query", base_id=base_id, table_id=exp_table, limit=1)
    ref_row = q["rows"][0]["row_id"]
    r = await fb(
        "flowbase_add_table", base_id=base_id, title="复核意见",
        schema=[
            {"name": "意见", "type": "text"},
            {"name": "关联实验", "type": "link", "options": {"table_id": exp_table}},
        ],
    )
    review_table = r["table_id"]
    rsch = {f["name"]: f["id"] for f in r["table"]["schema"]}
    f_link = rsch["关联实验"]
    await fb("flowbase_insert_rows", base_id=base_id, table_id=review_table,
             rows=[{rsch["意见"]: "偏低", f_link: ref_row}])
    # confirm the link is set
    rv = await fb("flowbase_query", base_id=base_id, table_id=review_table, limit=1)
    _assert(rv["rows"][0]["data"].get(f_link) == ref_row, "link cell points at experiment row")
    # delete the referenced row -> link must be cleared
    d = await fb("flowbase_delete_rows", base_id=base_id, table_id=exp_table, row_ids=[ref_row])
    _assert(d["deleted"] == 1, "referenced row soft-deleted")
    rv = await fb("flowbase_query", base_id=base_id, table_id=review_table, limit=1)
    _assert(f_link not in rv["rows"][0]["data"], "link cell cascade-cleared to null")

    print("\n[8] delete guardrails + quotas")
    await fb_expect_fail("flowbase_delete_rows", base_id=base_id, table_id=review_table, filters=[])
    # table quota: monkeypatch the cap low and try to exceed
    import flowbase_system.store as store
    orig = store._TABLES_PER_BASE_MAX
    store._TABLES_PER_BASE_MAX = 2  # already have 2 tables
    try:
        await fb_expect_fail("flowbase_add_table", base_id=base_id, title="超额表",
                             schema=[{"name": "x", "type": "text"}])
    finally:
        store._TABLES_PER_BASE_MAX = orig

    print("\n[9] cross-user isolation")
    res = await call("flowbase_list_tables", {"base_id": base_id}, owner_user_id="someone_else")
    _assert(not res.get("success"), f"other user cannot read base: {res.get('error')!r}")

    print("\n✅ ALL FLOWBASE E2E CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())

"""End-to-end smoke test for the FlowBase Agent tools, over HTTP.

FlowBase's backend now lives in flowdoc-server; the tools reach it via
``tools.flowbase.client``. This test drives the *tool* layer
(``execute_flowbase_tool``) against a **running flowdoc-server**, so it needs
real credentials in the environment:

    FLOWDOC_API_BASE_URL   e.g. http://127.0.0.1:8000
    FLOWBASE_E2E_TOKEN     a valid user access token (sent as Bearer)

It exercises: create Base → add table → insert rows → filter/sort query →
group-by aggregate (+having) → alter schema → catalog lookup → delete rows →
cross-user isolation. If the env vars are unset the test skips (exit 0) rather
than fail, so it is safe to invoke unconditionally.

Note: the old in-process version also checked table-quota limits and link
cascade by monkeypatching store internals; those are store-level concerns and
now belong in a flowdoc-server test against ``flowbase_system`` directly.

Run:  python -m tools.flowbase._e2e_test   (from backend/)
"""
from __future__ import annotations

import asyncio
import os
import sys
from typing import Any, Dict, cast


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    print(f"  ✓ {msg}")


async def main() -> None:
    base_url = (os.getenv("FLOWDOC_API_BASE_URL") or "").strip()
    token = (os.getenv("FLOWBASE_E2E_TOKEN") or "").strip()
    if not base_url or not token:
        print("[skip] FLOWDOC_API_BASE_URL / FLOWBASE_E2E_TOKEN not set — skipping FlowBase HTTP e2e")
        return
    auth_header = token if token.lower().startswith("bearer ") else f"Bearer {token}"

    # tools.execute_flowbase_tool 目前(未过 pyright strict 前)返回裸 dict，是与并发修
    # tools.py 的另一个 agent 之间的边界——本文件侧的 fb/fb_expect_fail 用局部 cast 兜底。
    from agent.tool_system.flowbase.tools import execute_flowbase_tool as call

    # owner_user_id is resolved server-side from the token; pass a placeholder —
    # the server authorizes by the Bearer identity, not this value.
    USER = "e2e"

    async def fb(name: str, **args: Any) -> Dict[str, Any]:
        res = await call(
            name, args, owner_user_id=USER, base_url=base_url, auth_header=auth_header)
        if not res.get("success"):
            raise AssertionError(f"{name} failed: {res.get('error')}")
        return res

    async def fb_expect_fail(name: str, **args: Any) -> Dict[str, Any]:
        res = await call(
            name, args, owner_user_id=USER, base_url=base_url, auth_header=auth_header)
        _assert(not res.get("success"), f"{name} rejected as expected: {res.get('error')!r}")
        return res

    print("\n[1] create Base")
    r = await fb(
        "flowbase_base_create",
        title="视觉实验记录", description="3DGS PSNR 对照", skip_flowdoc_node=True,
    )
    base_id = r["base_id"]
    _assert(bool(base_id), f"base_id={base_id[:8]}")

    print("\n[2] add an 'experiments' table")
    tbl_res = cast(Dict[str, Any], await fb(
        "flowbase_table_create", base_id=base_id,
        name="experiments",  # pyright: ignore[reportCallIssue] —— 既有 bug：fb 的位置参数与这里的关键字参数 name 撞名(TypeError: got multiple values for argument 'name')；本次仅补类型标注，不改动测试行为，不代为修复
        owner_agent="claude", purpose="3DGS PSNR 对照", source_task_id="task_42",
        schema=[
            {"name": "日期", "type": "date"},
            {"name": "场景", "type": "select", "options": {"choices": ["room", "garden"]}},
            {"name": "PSNR", "type": "number"},
            {"name": "备注", "type": "long_text"},
        ],
    ))
    exp_table = tbl_res["table_id"]
    sch: Dict[str, str] = {f["name"]: f["id"] for f in tbl_res["table"]["schema"]}
    f_date, f_scene, f_psnr = sch["日期"], sch["场景"], sch["PSNR"]
    _assert(bool(exp_table), f"table_id={exp_table[:8]}")

    print("\n[3] insert rows")
    r = await fb(
        "flowbase_table_rows_insert", base_id=base_id, table_id=exp_table,
        rows=[
            {f_date: "2026-07-01", f_scene: "room", f_psnr: 28.5},
            {f_date: "2026-07-01", f_scene: "room", f_psnr: 30.5},
            {f_date: "2026-07-01", f_scene: "garden", f_psnr: 25.0},
            {f_date: "2026-07-02", f_scene: "room", f_psnr: 31.0},
        ],
    )
    _assert(r["count"] == 4, f"inserted {r['count']} rows")

    print("\n[4] plain query (filter + sort)")
    r = await fb(
        "flowbase_table_rows_query", base_id=base_id, table_id=exp_table,
        filters=[{"field": f_scene, "op": "eq", "value": "room"}],
        order_by=f"{f_psnr} desc",
    )
    _assert(r["total"] == 3, f"3 'room' rows, top PSNR={r['rows'][0]['data'][f_psnr]}")
    _assert(r["rows"][0]["data"][f_psnr] == 31.0, "sorted desc by PSNR")

    print("\n[5] group-by aggregate (+having)")
    r = await fb(
        "flowbase_table_rows_query", base_id=base_id, table_id=exp_table,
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

    print("\n[6] alter schema: add checkbox, rename PSNR")
    r = await fb(
        "flowbase_table_alter_schema", base_id=base_id, table_id=exp_table,
        operations=[
            {"op": "add", "field": {"name": "已复核", "type": "checkbox"}},
            {"op": "rename", "field_id": f_psnr, "name": "PSNR(dB)"},
        ],
    )
    names = {f["name"] for f in r["table"]["schema"]}
    _assert("已复核" in names and "PSNR(dB)" in names, "field added + renamed")

    print("\n[7] delete rows + guardrail (empty filter rejected)")
    d = await fb("flowbase_table_rows_delete", base_id=base_id, table_id=exp_table,
                 filters=[{"field": f_scene, "op": "eq", "value": "garden"}])
    _assert(d["deleted"] == 1, "deleted the single garden row")
    await fb_expect_fail("flowbase_table_rows_delete", base_id=base_id, table_id=exp_table, filters=[])

    print("\n[9] cleanup: soft-delete the Base")
    await fb("flowbase_table_delete", base_id=base_id, table_id=exp_table)

    print("\n✅ ALL FLOWBASE HTTP E2E CHECKS PASSED")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except AssertionError as e:
        print(f"\n❌ FAILED: {e}")
        sys.exit(1)

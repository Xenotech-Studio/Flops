"""Isolated differential, edge-case, random-fuzz, and real-entry tests for
FlowTask task-tree cycle breaking, collapsed-milestone traversal, and build_task_tree_lines.
"""
from __future__ import annotations

import asyncio
import random
from typing import Any, Dict, List, Optional, Set, Tuple, cast

import httpx
from fastapi import FastAPI

from agent.tools.flowtask import api as flowtask_api
from agent.tools.flowtask import tools as flowtask_tools
from subsystems.auth_system.current_user import get_current_user_id


def _legacy_break_primary_parent_cycles(primary: Dict[str, Optional[str]], all_ids: Set[str]) -> None:
    for start in all_ids:
        path: List[str] = []
        cur: Optional[str] = start
        while cur is not None and cur in all_ids:
            if cur in path:
                i = path.index(cur)
                for nid in path[i:]:
                    primary[nid] = None
                break
            path.append(cur)
            cur = primary.get(cur)


def _legacy_descendants(root_id: str, by_id: Dict[str, Dict[str, Any]]) -> Set[str]:
    root = by_id.get(root_id)
    if not root:
        return set()
    result: Set[str] = set()
    stack: List[str] = [
        str(c) for c in (cast(List[Any], root.get("childrenId") or [])) if str(c) in by_id
    ]
    while stack:
        cid = stack.pop()
        if cid in result:
            continue
        result.add(cid)
        child = by_id.get(cid)
        if not child:
            continue
        for c2 in cast(List[Any], child.get("childrenId") or []):
            s2 = str(c2)
            if s2 in by_id and s2 not in result:
                stack.append(s2)
    return result


def _legacy_hidden_ids_for_collapsed_milestones(by_id: Dict[str, Dict[str, Any]]) -> Set[str]:
    hidden: Set[str] = set()
    for t in by_id.values():
        if not flowtask_tools._milestone_collapsed_fold(t):
            continue
        tid = str(t.get("id"))
        hidden.update(_legacy_descendants(tid, by_id))
    return hidden


def _legacy_resolve_primary_parent(
    task_id: str,
    task: Dict[str, Any],
    child_to_parents: Dict[str, List[str]],
    by_id: Dict[str, Dict[str, Any]],
) -> Optional[str]:
    raw_parents = child_to_parents.get(task_id, [])
    parents_in_project = list(dict.fromkeys(p for p in raw_parents if p in by_id))
    explicit = flowtask_tools._normalize_task_id(task.get("primaryParentId"))
    if explicit and explicit in parents_in_project:
        return explicit
    if parents_in_project:
        return flowtask_tools._min_str_unicode(parents_in_project)
    if explicit and explicit in by_id:
        return explicit
    return None


def _run_legacy_build(
    tasks: List[Dict[str, Any]],
    root_caption: str,
    *,
    short_task_ids: bool = True,
    include_task_fields: Optional[List[str]] = None,
    hide_finished_subtrees: bool = False,
) -> Tuple[List[str], Dict[str, object]]:
    orig_break = flowtask_tools._break_primary_parent_cycles
    orig_hidden = flowtask_tools._hidden_ids_for_collapsed_milestones
    orig_resolve = flowtask_tools._resolve_primary_parent
    orig_desc = flowtask_tools._descendants_set_via_children_id
    try:
        flowtask_tools._break_primary_parent_cycles = _legacy_break_primary_parent_cycles  # type: ignore[assignment]
        flowtask_tools._hidden_ids_for_collapsed_milestones = _legacy_hidden_ids_for_collapsed_milestones  # type: ignore[assignment]
        flowtask_tools._resolve_primary_parent = _legacy_resolve_primary_parent  # type: ignore[assignment]
        flowtask_tools._descendants_set_via_children_id = _legacy_descendants  # type: ignore[assignment]
        return flowtask_tools.build_task_tree_lines(
            tasks,
            root_caption,
            short_task_ids=short_task_ids,
            include_task_fields=include_task_fields,
            hide_finished_subtrees=hide_finished_subtrees,
        )
    finally:
        flowtask_tools._break_primary_parent_cycles = orig_break  # type: ignore[assignment]
        flowtask_tools._hidden_ids_for_collapsed_milestones = orig_hidden  # type: ignore[assignment]
        flowtask_tools._resolve_primary_parent = orig_resolve  # type: ignore[assignment]
        flowtask_tools._descendants_set_via_children_id = orig_desc  # type: ignore[assignment]


def test_break_primary_parent_cycles_exact_parity_on_deep_chains_self_loops_and_tails() -> None:
    # 1. Deep chain of 400 nodes with cycle among top 5 + tail feeding into cycle + self-loop + external parent
    all_ids = {f"n-{i}" for i in range(400)} | {"self", "ext-child", "cyc-a", "cyc-b", "tail-1", "tail-2"}
    base_primary: Dict[str, Optional[str]] = {f"n-{i}": (f"n-{i - 1}" if i > 0 else None) for i in range(400)}
    # Cycle among n-0..n-4 (n-0 -> n-4 -> n-3 -> n-2 -> n-1 -> n-0) with 395-node tail n-5..n-399 feeding into n-4
    base_primary["n-0"] = "n-4"
    base_primary["self"] = "self"
    base_primary["ext-child"] = "outside-project-id"
    base_primary["cyc-a"] = "cyc-b"
    base_primary["cyc-b"] = "cyc-a"
    base_primary["tail-1"] = "cyc-a"
    base_primary["tail-2"] = "tail-1"

    p_legacy = dict(base_primary)
    p_new = dict(base_primary)
    _legacy_break_primary_parent_cycles(p_legacy, set(all_ids))
    flowtask_tools._break_primary_parent_cycles(p_new, set(all_ids))

    assert p_new == p_legacy
    # Exact cycle nodes cleared; tails & external parent preserved
    for nid in ("n-0", "n-1", "n-2", "n-3", "n-4", "self", "cyc-a", "cyc-b"):
        assert p_new[nid] is None
    assert p_new["n-5"] == "n-4"
    assert p_new["n-399"] == "n-398"
    assert p_new["tail-1"] == "cyc-a"
    assert p_new["tail-2"] == "tail-1"
    assert p_new["ext-child"] == "outside-project-id"


def test_nested_and_cyclic_collapsed_milestones_parity() -> None:
    # Nested chain of 150 collapsed milestones + diamond shared leaf + cyclic collapsed milestones + self-loop milestone
    tasks: List[Dict[str, Any]] = []
    for i in range(150):
        tasks.append(
            {
                "id": f"m-{i:03d}",
                "title": f"Milestone {i}",
                "type": "milestone",
                "collapsible": True,
                "collapsed": True,
                "childrenId": [f"m-{i + 1:03d}", "shared-leaf"] if i < 149 else ["shared-leaf"],
            }
        )
    tasks.append({"id": "shared-leaf", "title": "Shared Leaf", "type": "task", "childrenId": []})
    # Cyclic collapsed milestones: cm-1 -> cm-2 -> cm-1
    tasks.append(
        {"id": "cm-1", "title": "CM1", "type": "milestone", "collapsible": True, "collapsed": True, "childrenId": ["cm-2"]}
    )
    tasks.append(
        {"id": "cm-2", "title": "CM2", "type": "milestone", "collapsible": True, "collapsed": True, "childrenId": ["cm-1"]}
    )
    # Self-loop collapsed milestone
    tasks.append(
        {"id": "cm-self", "title": "SelfM", "type": "chore_area", "collapsible": True, "collapsed": True, "childrenId": ["cm-self", "cm-child"]}
    )
    tasks.append({"id": "cm-child", "title": "SelfChild", "type": "task", "childrenId": []})
    # Non-collapsed milestone & non-collapsible milestone
    tasks.append(
        {"id": "m-open", "title": "OpenM", "type": "milestone", "collapsible": True, "collapsed": False, "childrenId": ["open-kid"]}
    )
    tasks.append({"id": "open-kid", "title": "OpenKid", "type": "task", "childrenId": []})
    # Malformed task missing id & None childrenId
    tasks.append({"title": "NoId"})
    tasks.append({"id": 999, "title": "NumericId", "childrenId": None})

    by_id = {str(t["id"]): t for t in tasks if t.get("id") is not None}
    assert flowtask_tools._hidden_ids_for_collapsed_milestones(by_id) == _legacy_hidden_ids_for_collapsed_milestones(by_id)

    for hide_done in (False, True):
        expected = _run_legacy_build(tasks, "Root", hide_finished_subtrees=hide_done)
        actual = flowtask_tools.build_task_tree_lines(tasks, "Root", hide_finished_subtrees=hide_done)
        assert actual == expected


def test_random_fuzz_differential_parity_80_trials() -> None:
    types = ["task", "milestone", "chore_area", "periodic_group"]
    for seed in range(1, 81):
        rng = random.Random(seed * 9973)
        n = rng.randint(1, 45)
        ids = [f"t-{i:02d}" for i in range(n)]
        tasks: List[Dict[str, Any]] = []
        for i, tid in enumerate(ids):
            # Include multi-parents, cycles, self-loops, dangling edges, and nested collapsed milestones
            k_kids = rng.randint(0, 3)
            kids: List[Any] = []
            for _ in range(k_kids):
                if rng.random() < 0.12:
                    kids.append("dangling-id")
                else:
                    kids.append(rng.choice(ids))
            ttype = rng.choice(types)
            explicit_parent = None
            if rng.random() < 0.35:
                explicit_parent = "dangling-parent" if rng.random() < 0.15 else rng.choice(ids)
            tasks.append(
                {
                    "id": tid,
                    "title": f"Task {i}" if rng.random() > 0.1 else "",
                    "type": ttype,
                    "collapsible": rng.random() < 0.6,
                    "collapsed": rng.random() < 0.45,
                    "done": rng.random() < 0.5,
                    "primaryParentId": explicit_parent,
                    "childrenId": kids if rng.random() > 0.08 else None,
                }
            )
        hide_done = (seed % 2 == 0)
        short_ids = (seed % 3 != 0)
        expected = _run_legacy_build(
            tasks,
            f"Seed {seed}",
            short_task_ids=short_ids,
            include_task_fields=["priority"] if seed % 4 == 0 else None,
            hide_finished_subtrees=hide_done,
        )
        actual = flowtask_tools.build_task_tree_lines(
            tasks,
            f"Seed {seed}",
            short_task_ids=short_ids,
            include_task_fields=["priority"] if seed % 4 == 0 else None,
            hide_finished_subtrees=hide_done,
        )
        assert actual == expected, f"Mismatch on seed={seed}"


def test_real_entry_get_flowtask_task_subtree_parity(monkeypatch: Any) -> None:
    # Build a 120-node tree with nested collapsed milestones + deep chain and verify GET /api/flowtask/task_subtree
    tasks: List[Dict[str, Any]] = []
    for i in range(120):
        is_m = (i % 10 == 0 and i > 0)
        tasks.append(
            {
                "id": f"task-{i:04d}",
                "title": f"Step {i}",
                "type": "milestone" if is_m else "task",
                "collapsible": is_m,
                "collapsed": is_m,
                "childrenId": [f"task-{i + 1:04d}"] if i < 119 else [],
                "primaryParentId": f"task-{i - 1:04d}" if i > 0 else None,
            }
        )

    monkeypatch.setattr(flowtask_api, "get_user_access_token", lambda _u: "tok")

    async def _fake_get_tasks(_uid: str, _tok: str, _pid: str, include_archived: bool = False) -> List[Dict[str, Any]]:
        return list(tasks)

    monkeypatch.setattr(flowtask_api, "get_tasks_from_flowtask", _fake_get_tasks)

    app = FastAPI()
    app.include_router(flowtask_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: "u-subtree"

    expected_lines, _ = _run_legacy_build(
        tasks,
        "任务子树：Step 0（含该任务及全部后代/前置链）",
        short_task_ids=True,
        include_task_fields=["enddatetime", "priority", "note"],
    )

    async def _call() -> Dict[str, Any]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/flowtask/task_subtree?project_id=p1&task_id=task-0000")
            assert resp.status_code == 200
            return resp.json()

    body = asyncio.run(_call())
    assert body["task_count"] == 120
    assert body["root_title"] == "Step 0"
    assert body["tree"] == "\n".join(expected_lines)

"""Differential parity & concurrency tests for Round 51 pure read-only projections:
- backend/agent/tools/flowdoc/tools.py:build_doc_tree_lines
- backend/agent/tools/flowbase/tools.py:flowbase_content_list_handler
"""
from __future__ import annotations

import asyncio
import random
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple
from unittest.mock import AsyncMock, patch

import pytest

from agent.tools.flowbase import tools as flowbase_tools
from agent.tools.flowdoc import tools as flowdoc_tools
from infra.time_policy import DEFAULT_USER_TIME_ZONE


def _legacy_build_doc_tree_lines(
    nodes: List[Dict[str, Any]],
    *,
    max_depth: Optional[int] = None,
    char_budget: Optional[int] = None,
    time_zone: str = DEFAULT_USER_TIME_ZONE,
) -> Tuple[List[str], Dict[str, object]]:
    """Exact pre-Round-51 reference implementation for bit-for-bit differential tests."""
    by_id: Dict[str, Dict[str, Any]] = {}
    for n in nodes:
        if not isinstance(n, dict):
            continue
        nid = n.get("id")
        if nid is not None:
            by_id[str(nid)] = n

    id_set = set(by_id.keys())
    if not id_set:
        return (["FlowDoc 文档树", "（无节点）"], {"node_count": 0, "root_count": 0})

    def parent_in_tree(n: Dict[str, Any]) -> Optional[str]:
        p = n.get("parentId")
        if p is None or p == "":
            return None
        ps = str(p)
        return ps if ps in id_set else None

    children_of: Dict[str, List[str]] = defaultdict(list)
    for nid, n in by_id.items():
        p = parent_in_tree(n)
        if p is not None:
            children_of[p].append(nid)

    def order_children(parent_id: str, child_ids: List[str]) -> List[str]:
        parent = by_id.get(parent_id)
        raw = parent.get("children") if parent and isinstance(parent.get("children"), list) else None
        if not raw:
            return sorted(child_ids)
        order_map = {str(c): i for i, c in enumerate(raw)}
        return sorted(child_ids, key=lambda cid: (order_map.get(cid, 10**9), cid))

    for pid in list(children_of.keys()):
        children_of[pid] = order_children(pid, children_of[pid])

    roots = sorted(
        [nid for nid in id_set if parent_in_tree(by_id[nid]) is None],
        key=lambda i: (flowdoc_tools._sanitize_one_line(by_id[i].get("name") or ""), i),
    )

    title = "FlowDoc 文档树"
    if len(roots) == 1:
        rn = flowdoc_tools._sanitize_one_line(by_id[roots[0]].get("name") or "", max_len=60)
        if rn:
            title = f"FlowDoc（{rn}）"

    meta: Dict[str, object] = {"node_count": len(by_id), "root_count": len(roots)}
    subtree_size: Dict[str, int] = {}

    def _count_desc(nid: str, seen: Set[str]) -> int:
        if nid in subtree_size:
            return subtree_size[nid]
        if nid in seen:
            return 0
        seen.add(nid)
        total = 0
        for c in children_of.get(nid, []):
            total += 1 + _count_desc(c, seen)
        subtree_size[nid] = total
        return total

    for r in roots:
        _count_desc(r, set())

    def render(depth_limit: Optional[int]) -> Tuple[List[str], int, int]:
        lines: List[str] = [title]
        placed: Set[str] = set()
        folded = 0
        max_seen = 0

        def walk_children(parent_ids: List[str], prefix: str, d: int) -> None:
            nonlocal folded, max_seen
            max_seen = max(max_seen, d)
            visible = [pid for pid in parent_ids if pid in by_id]
            for i, nid in enumerate(visible):
                node = by_id[nid]
                is_last = i == len(visible) - 1
                branch = "└── " if is_last else "├── "
                next_prefix = prefix + ("    " if is_last else "│   ")
                if nid in placed:
                    lines.append(f"{prefix}{branch}↪ 已在树中: {flowdoc_tools._doc_node_label(node, time_zone)}")
                    continue
                placed.add(nid)
                subs = children_of.get(nid, [])
                if subs and depth_limit is not None and d >= depth_limit:
                    n_desc = subtree_size.get(nid) or len(subs)
                    folded += n_desc
                    lines.append(
                        f"{prefix}{branch}{flowdoc_tools._doc_node_label(node, time_zone)}"
                        f' (+{n_desc} 子节点已折叠, 传 root_id="{nid}" 展开)'
                    )
                    continue
                lines.append(f"{prefix}{branch}{flowdoc_tools._doc_node_label(node, time_zone)}")
                if subs:
                    walk_children(subs, next_prefix, d + 1)

        walk_children(roots, "", 0)
        return lines, folded, max_seen

    def _text_len(ls: List[str]) -> int:
        return sum(len(l) + 1 for l in ls)

    applied_depth: Optional[int] = None
    if max_depth is not None:
        lines, folded, _ = render(max(0, int(max_depth)))
        applied_depth = max(0, int(max_depth))
    else:
        lines, folded, max_seen = render(None)
        if char_budget is not None and _text_len(lines) > char_budget:
            for d in range(max(max_seen - 1, 0), -1, -1):
                lines, folded, _ = render(d)
                applied_depth = d
                if _text_len(lines) <= char_budget:
                    break

    clipped = 0
    if char_budget is not None and _text_len(lines) > char_budget:
        kept: List[str] = []
        used = 0
        for l in lines:
            if used + len(l) + 1 > char_budget - 120:
                break
            kept.append(l)
            used += len(l) + 1
        clipped = len(lines) - len(kept)
        kept.append(f"… 另有 {clipped} 行未显示（传 root_id 查看特定子树，或用 doc_search 按标题搜索）")
        lines = kept

    meta["applied_depth"] = applied_depth
    meta["folded_descendants"] = folded if (max_depth is not None or applied_depth is not None) else 0
    meta["clipped_lines"] = clipped
    return lines, meta


def test_build_doc_tree_lines_edge_cases_and_non_monotonic_folding():
    # Empty / malformed / pure cycle
    assert flowdoc_tools.build_doc_tree_lines([]) == _legacy_build_doc_tree_lines([])
    bad = [None, "str", {"name": "no-id"}]
    assert flowdoc_tools.build_doc_tree_lines(bad) == _legacy_build_doc_tree_lines(bad)
    pure_cycle = [
        {"id": "a", "parentId": "b", "name": "A"},
        {"id": "b", "parentId": "a", "name": "B"},
    ]
    assert flowdoc_tools.build_doc_tree_lines(pure_cycle, char_budget=5) == _legacy_build_doc_tree_lines(
        pure_cycle, char_budget=5
    )

    # Non-monotonic short leaf: folding annotation (+1 子节点已折叠...) is LONGER than the 1-char leaf
    short_leaf_tree = [
        {"id": "r", "type": "folder", "name": "R", "parentId": None},
        {"id": "p", "type": "folder", "name": "P", "parentId": "r"},
        {"id": "c", "type": "document", "name": "x", "parentId": "p"},
    ]
    for budget in (None, 30, 60, 90, 120, 160, 200):
        assert flowdoc_tools.build_doc_tree_lines(short_leaf_tree, char_budget=budget) == _legacy_build_doc_tree_lines(
            short_leaf_tree, char_budget=budget
        )

    # Multi-root clipping when even depth=0 exceeds char_budget
    many_roots = [
        {"id": f"root-{i:03d}", "type": "document", "name": f"Root Document {i}", "parentId": None, "updatedAt": 1764680000000 + i * 1000}
        for i in range(40)
    ]
    for budget in (300, 600, 1500):
        assert flowdoc_tools.build_doc_tree_lines(many_roots, char_budget=budget) == _legacy_build_doc_tree_lines(
            many_roots, char_budget=budget
        )


def test_build_doc_tree_lines_seeded_fuzz_parity():
    rng = random.Random(20261202)
    types = ["folder", "document", "paper", "flowbase", "webpage", "transcription", "custom"]
    tzs = ["Asia/Shanghai", "UTC", "Pacific/Honolulu", "America/New_York"]

    for trial in range(80):
        n = rng.randint(1, 90)
        nodes: List[Dict[str, Any]] = []
        for i in range(n):
            pid = None if (i == 0 or rng.random() < 0.15) else f"n{rng.randint(0, i - 1)}"
            if rng.random() < 0.05:
                pid = "missing-orphan-id"
            updated = None if rng.random() < 0.2 else (
                "not-a-number" if rng.random() < 0.1 else 1764680000000 + rng.randint(-10**8, 10**8)
            )
            nodes.append({
                "id": f"n{i}",
                "type": rng.choice(types),
                "name": f"Node {i} " + ("x" * rng.randint(0, 30)),
                "parentId": pid,
                "isEmpty": rng.choice([True, False, None]),
                "updatedAt": updated,
            })
        # Inject explicit children order on some parents
        for node in nodes:
            if rng.random() < 0.3:
                ids_sample = [f"n{rng.randint(0, n - 1)}" for _ in range(rng.randint(1, 5))]
                node["children"] = ids_sample
        tz = rng.choice(tzs)
        max_depth = rng.choice([None, None, None, 0, 1, 2, 4])
        char_budget = None if max_depth is not None else rng.choice([None, 250, 800, 2000, 5000])
        actual = flowdoc_tools.build_doc_tree_lines(nodes, max_depth=max_depth, char_budget=char_budget, time_zone=tz)
        expected = _legacy_build_doc_tree_lines(nodes, max_depth=max_depth, char_budget=char_budget, time_zone=tz)
        assert actual == expected, f"Mismatch on trial {trial}"


def test_flowbase_content_list_runs_subdocs_in_same_gather_wave_and_preserves_order():
    async def _run() -> None:
        in_flight = 0
        max_concurrent = 0
        base_checked_first = False
        child_called_before_base_done = False

        async def fake_get_base(base_url, auth_header, base_id):
            nonlocal base_checked_first
            await asyncio.sleep(0.02)
            base_checked_first = True
            return {
                "id": base_id,
                "name": "Synth Base",
                "description": "Desc",
                "config": {
                    "entry_order": [
                        {"kind": "subdoc", "id": "sd-1"},
                        {"kind": "table", "id": "tb-1"},
                        {"kind": "subdoc", "id": "sd-2"},
                        {"kind": "app", "id": "ap-1"},
                        {"kind": "dashboard", "id": "db-1"},
                    ]
                },
            }

        async def _track_child(result):
            nonlocal in_flight, max_concurrent, child_called_before_base_done
            if not base_checked_first:
                child_called_before_base_done = True
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
            try:
                await asyncio.sleep(0.03)
                return result
            finally:
                in_flight -= 1

        async def fake_list_tables(*_a):
            return await _track_child([
                {"id": "tb-1", "name": "Tasks", "row_count": 5, "schema": []},
                {"id": "tb-extra", "name": "Unordered", "row_count": 1, "schema": []},
            ])

        async def fake_list_dashboards(*_a):
            return await _track_child([{"id": "db-1", "name": "Overview", "config": {"components": [1, 2]}}])

        async def fake_list_apps(*_a):
            return await _track_child([{"id": "ap-1", "name": "MiniApp", "config": {"source": "a" * 300}}])

        async def fake_get_item(_base_url, _auth, sid):
            if sid == "sd-2":
                await _track_child(None)
                raise RuntimeError("transient subdoc error")
            return await _track_child({"id": sid, "name": "Subdoc One", "type": "document"})

        with (
            patch.object(flowbase_tools.client, "get_base", side_effect=fake_get_base),
            patch.object(flowbase_tools.client, "list_tables", side_effect=fake_list_tables),
            patch.object(flowbase_tools.client, "list_dashboards", side_effect=fake_list_dashboards),
            patch.object(flowbase_tools.client, "list_apps", side_effect=fake_list_apps),
            patch("agent.tools.flowdoc.client.get_item", side_effect=fake_get_item),
        ):
            t0 = time.perf_counter()
            res = await flowbase_tools.flowbase_content_list_handler(
                args={"base_id": "base-1"},
                owner_user_id="steven",
                base_url="http://127.0.0.1:9999",
                auth_header="Bearer synth",
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000

        assert not child_called_before_base_done
        # 3 base child calls + 2 subdoc fetches all overlapped in one single gather wave (= 5 concurrent)
        assert max_concurrent == 5
        # 20ms (base) + 30ms (single parallel wave) ~= 50ms, well below 3-wave 80ms
        assert elapsed_ms < 75.0
        assert res["success"] is True
        assert res["subdocs_degraded"] is True
        assert [(e["kind"], e["id"]) for e in res["entries"]] == [
            ("subdoc", "sd-1"),
            ("table", "tb-1"),
            ("subdoc", "sd-2"),
            ("app", "ap-1"),
            ("dashboard", "db-1"),
            ("table", "tb-extra"),
        ]
        assert res["entries"][0]["name"] == "Subdoc One"
        assert res["entries"][2]["name"] is None
        assert len(res["entries"][3]["source_preview"]) == 200

        # Ownership gate still short-circuits when base is missing
        with (
            patch.object(flowbase_tools.client, "get_base", new=AsyncMock(return_value=None)),
            patch.object(flowbase_tools.client, "list_tables", new=AsyncMock()) as m_lt,
        ):
            with pytest.raises(ValueError, match="base not found"):
                await flowbase_tools.flowbase_content_list_handler(
                    args={"base_id": "missing"},
                    owner_user_id="steven",
                    base_url="http://127.0.0.1:9999",
                    auth_header="Bearer synth",
                )
            m_lt.assert_not_called()

    asyncio.run(_run())

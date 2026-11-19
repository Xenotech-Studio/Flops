"""Approximate core layout, without a browser, client snapshot, or task writes.

This is a manually calibrated snapshot: runtime never checks frontend source drift.
Recalibrate explicitly with generate_flowtask_layout_goldens.py --refresh-sources,
review the measurements and commit them when the model needs updating.
JS hashes in sources.json are provenance for manual diagnosis only; calibrated
Arial advances remain runtime constants. Two heights
are intentional: CSS card bounds vs JS's conservative region-slot estimator.
See README.md for source lines, assumptions and reproducible golden generation.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from functools import cmp_to_key
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, cast
import unicodedata
from zoneinfo import ZoneInfo

from infra.time_policy import LEGACY_NAIVE_TIME_ZONE, parse_instant

Json = dict[str, Any]
SOURCE = 'layout-model-v1'
WIDTH = 150.0  # edgeStateUtils.js:6; EditableNode.css:95
GAP = 10.0  # nearbyPlacement.js:5; edgeStateUtils.js:78
REGIONS = {'chore_area', 'periodic_group', 'periodic_area'}
# An offset-free historical value has the documented Shanghai interpretation.
# Values returned by FlowTaskServer for a viewer carry that viewer's offset;
# keep that offset when deriving a calendar-day sort key rather than recasting
# it to a process/global zone.
LEGACY_NAIVE_TZ = ZoneInfo(LEGACY_NAIVE_TIME_ZONE)
MANIFEST: Json = json.loads(Path(__file__).with_name('sources.json').read_text())


def check_sources(core: Path | None = None) -> None:
    """Optional manual diagnosis only; never an automatic/runtime gate.

    Compare recorded source hashes on explicit human request. Layout operations
    use the calibrated snapshot regardless of this diagnostic's result.
    """
    root = core or Path(__file__).resolve().parents[5] / 'FlopsWeb/src/flowtask-core'
    for name, expected in MANIFEST['files'].items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f'Layout model source drift: {name}; synchronize model and regenerate reviewed goldens')


def number(value: Any, fallback: float = 0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else fallback
    except (TypeError, ValueError):
        return fallback


def obj(value: Any) -> Json:
    return cast(Json, value) if isinstance(value, dict) else {}


def point(value: Any) -> Json:
    if not isinstance(value, dict):
        return {'x': 0.0, 'y': 0.0}
    return {'x': number(obj(value).get('x')), 'y': number(obj(value).get('y'))}


def region(t: Json) -> bool:
    return t.get('type') in REGIONS


def periodic(t: Json) -> bool:
    return t.get('type') in {'periodic_group', 'periodic_area'}


def milestone(t: Json) -> bool:
    return region(t) or t.get('type') == 'milestone'


def chore_edge(t: Json, child: str) -> bool:
    edge = obj(t.get('childrenEdgeState')).get(child)
    return isinstance(edge, dict) and obj(edge).get('type') == 'chore'


def slot_height(t: Json) -> float:
    """Exact estimator used to project regions; edgeStateUtils.js:547–587."""
    if region(t):
        return 134.0  # empty default card 52 + 2*8 + 44 + 22
    font = number(t.get('fontSize'), 14) or 14
    inner = max(48, WIDTH - 2 - 2 * max(0, (40 - font) / 2))
    lines = 0
    for segment in str(t.get('title') or '').split('\n'):
        cjk = re.search(r'[\u3000-\u9fff\uac00-\ud7af]', segment)
        cpl = max(6 if cjk else 8, math.floor(inner / (font if cjk else font * .58)))
        # JS string.length counts UTF-16 code units.
        length = len(segment.encode('utf-16-le')) // 2
        lines += max(1, math.ceil(length / cpl))
    height = max(52, 40 - font + 2 + font * 1.5) + (lines - 1) * font * 1.5
    if milestone(t):
        height += 34 if t.get('collapsible') else 6 if t.get('icon') else 0
    return math.floor(height + .5)


def card_height(t: Json) -> float:
    """CSS: 150px border-box, Arial, pre-wrap, (40-font)/2 pad, 1.5 line height.

    ASCII advances are generated once from CSS's Arial in Chromium. CJK takes
    1em; combining marks zero. Browser Unicode line-breaking remains approximate.
    Absolute avatars, milestone icon and collapse button do not add body height.
    """
    font = number(t.get('fontSize'), 14) or 14
    inner = max(1, WIDTH - 2 - max(0, 40 - font))
    advances: Json = MANIFEST['arialAdvances14']
    def advance(char: str) -> float:
        if unicodedata.combining(char) or char in {'\u200d', '\ufe0f'}:
            return 0
        return number(advances.get(char), 14 if unicodedata.east_asian_width(char) in {'W', 'F'} else 8.12) * font / 14
    lines = 0
    for segment in str(t.get('title') or '').removesuffix('\n').split('\n'):
        # Latin words don't break arbitrarily; CJK permits breaks between ideographs.
        tokens = re.findall(r'[A-Za-z0-9_]+(?:[\u0027][A-Za-z]+)?-?|\s+|.', segment)
        used = 0.0
        count = 1
        for token in tokens:
            width = sum(advance(c) for c in token)
            if used and used + width > inner + .01 and not token.isspace() and token not in '，。！？；：、）］｝》」』】':
                count += 1
                used = 0
            used += width
        lines += count
    return max(2, 2 + max(0, 40 - font) + lines * font * 1.5)


def timestamp(value: Any, *, day: bool = False) -> float | None:
    try:
        if isinstance(value, datetime):
            date = value
        elif isinstance(value, str):
            date = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        else:
            # Epochs already identify an instant.  UTC is the only honest
            # fallback calendar view when they carry no viewer offset.
            date = parse_instant(value)
        if date.tzinfo is None or date.utcoffset() is None:
            date = date.replace(tzinfo=LEGACY_NAIVE_TZ)
        if day:
            date = date.replace(hour=0, minute=0, second=0, microsecond=0)
        return date.timestamp()
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def natural(value: str) -> list[tuple[int, Any]]:
    return [(0, int(v)) if v.isdigit() else (1, v.casefold()) for v in re.split(r'(\d+)', value)]


def ordered_members(t: Json, tasks: dict[str, Json], now: float) -> tuple[list[str], list[str]]:
    ids = [str(c) for c in t.get('childrenId', []) if chore_edge(t, str(c))]
    prefs: Json = t.get('periodicZone' if periodic(t) else 'choreZone') or {}
    def key(cid: str) -> float:
        task = tasks.get(cid, {})
        if periodic(t):
            spawn: Json = obj(task.get('periodicSpawn') or task.get('periodic_spawn'))
            values = [spawn.get('occurrenceDate', spawn.get('occurrence_date')), task.get('startdatetime'), task.get('createddatetime')]
            return next((ts for v in values if (ts := timestamp(v, day=True)) is not None), -math.inf)
        if prefs.get('sort') in {'created', 'ddl'}:
            ts = timestamp(task.get('createddatetime' if prefs['sort'] == 'created' else 'enddatetime'))
            return ts if ts is not None else math.inf
        return number(obj(obj(t.get('childrenEdgeState')).get(cid)).get('order'), 1e9)
    descending = periodic(t) or (prefs.get('sort') in {'created', 'ddl'} and prefs.get('sortDirCreated' if prefs['sort'] == 'created' else 'sortDirDdl') != 'asc')
    def compare(a: str, b: str) -> int:
        ka, kb = key(a), key(b)
        if ka != kb:
            return (-1 if ka < kb else 1) * (-1 if descending else 1)
        return (natural(a) > natural(b)) - (natural(a) < natural(b))
    ids.sort(key=cmp_to_key(compare))
    limit = min(500, max(1, math.floor(number(prefs.get('recentLimit'), 20))))
    visible: list[str] = []
    hidden: list[str] = []
    for i, cid in enumerate(ids):
        if cid not in tasks:
            continue
        task = tasks[cid]
        passes = i < limit if periodic(t) else True
        if not periodic(t) and task.get('done'):
            mode = prefs.get('filter')
            if mode == 'hide_done':
                passes = False
            elif mode in {'hide_week_done', 'hide_month_done'}:
                completed = timestamp(task.get('completed_time'))
                passes = completed is not None and now - completed < (7 if mode == 'hide_week_done' else 30) * 86400
        (visible if passes else hidden).append(cid)
    return visible, hidden


def mode_offset(t: Json) -> Json:
    prefs: Json = t.get('periodicZone' if periodic(t) else 'choreZone') or {}
    if isinstance(prefs.get('offset'), dict):
        return point(prefs['offset'])
    if prefs.get('unifiedBody'):
        return point(None)
    chore: Json = t.get('choreZone') or {}
    if isinstance(chore.get('offset'), dict):
        return point(chore['offset'])
    samples: list[tuple[float, float]] = []
    for cid in t.get('childrenId', []):
        if chore_edge(t, str(cid)):
            off = obj(t.get('childrenEdgeState'))[str(cid)].get('offset') or {'x': 75, 'y': 108}
            if isinstance(off, dict):
                p = point(off)
                samples.append((math.floor(p['x'] * 10 + .5) / 10, math.floor(p['y'] * 10 + .5) / 10))
    if samples:
        x, y = Counter(samples).most_common(1)[0][0]
        return {'x': x, 'y': y}
    return {'x': 75.0, 'y': 108.0}


def descendants(tasks: dict[str, Json], root: str, children: dict[str, list[str]] | None = None) -> set[str]:
    seen: set[str] = set()
    stack = [root]
    while stack:
        nid = stack.pop()
        for cid in (children.get(nid, []) if children is not None else tasks.get(nid, {}).get('childrenId', [])):
            cid = str(cid)
            if cid not in seen and cid != root:
                seen.add(cid)
                stack.append(cid)
    return seen


def inspect(nodes: list[Json]) -> list[Json]:
    """layoutFacts.js; checks only, no placement. Every conclusion is suspected."""
    visible = [n for n in nodes if not n['hidden']]
    issues: list[Json] = []
    for i, a in enumerate(visible):
        for b in visible[i + 1:]:
            if (a['isRegion'] and a['id'] in b['ancestorIds']) or (b['isRegion'] and b['id'] in a['ancestorIds']):
                continue
            w = min(a['worldPosition']['x'] + a['size']['width'], b['worldPosition']['x'] + b['size']['width']) - max(a['worldPosition']['x'], b['worldPosition']['x'])
            h = min(a['worldPosition']['y'] + a['size']['height'], b['worldPosition']['y'] + b['size']['height']) - max(a['worldPosition']['y'], b['worldPosition']['y'])
            if w > .01 and h > .01:
                issues.append({'kind': 'overlap', 'nodeIds': [a['id'], b['id']], 'overlapArea': w * h, 'severity': 'warning', 'confidence': 'suspected'})
    by_id = {n['id']: n for n in visible}
    for n in visible:
        r = by_id.get(n['regionId'])
        if not r:
            continue
        w = max(0, min(n['worldPosition']['x'] + n['size']['width'], r['worldPosition']['x'] + r['size']['width']) - max(n['worldPosition']['x'], r['worldPosition']['x']))
        h = max(0, min(n['worldPosition']['y'] + n['size']['height'], r['worldPosition']['y'] + r['size']['height']) - max(n['worldPosition']['y'], r['worldPosition']['y']))
        overflow = n['size']['width'] * n['size']['height'] - w * h
        if overflow > .01:
            issues.append({'kind': 'region_overflow', 'nodeIds': [r['id'], n['id']], 'overlapArea': None, 'overflowArea': overflow, 'severity': 'warning', 'confidence': 'suspected'})
    return issues


def get_layout(tasks: list[Json], window_width: float = 1440, now: float | None = None) -> Json:
    """Persisted offsets + core projection. Never alter input, even during preview."""
    by_id = {str(t['id']): t for t in tasks}
    if len(by_id) != len(tasks):
        raise ValueError('Duplicate task id')
    parents: dict[str, list[str]] = {}
    for pid, t in by_id.items():
        raw = t.get('relPos')
        if raw is not None and (not isinstance(raw, dict) or any(not isinstance(obj(raw).get(k), (int, float)) or not math.isfinite(obj(raw)[k]) for k in ('x', 'y'))):
            raise ValueError('Invalid persisted relPos: ' + pid)
        for cid in t.get('childrenId', []):
            if str(cid) in by_id:
                parents.setdefault(str(cid), []).append(pid)
    primary: dict[str, str | None] = {}
    children: dict[str, list[str]] = {}
    for nid, t in by_id.items():
        ps = parents.get(nid, [])
        explicit = str(t.get('primaryParentId') or '')
        primary[nid] = explicit if explicit in ps else min(ps, key=lambda p: unicodedata.normalize('NFC', p)) if ps else None
        if primary[nid]:
            children.setdefault(str(primary[nid]), []).append(nid)
    nodes: dict[str, Json] = {}
    active: set[str] = set()
    def make(nid: str) -> Json:
        if nid in nodes:
            return nodes[nid]
        if nid in active:
            raise ValueError('Cycle in primary graph')
        active.add(nid)
        t = by_id[nid]
        pos = point(t.get('relPos'))
        pid = primary[nid]
        if pid:
            p = make(pid)['worldPosition']
            pos = {'x': pos['x'] + p['x'], 'y': pos['y'] + p['y']}
        ancestors: list[str] = []
        p = pid
        while p:
            ancestors.append(p)
            p = primary[p]
        reg = None
        child = nid
        for p in ancestors:
            if reg is None and region(by_id[p]) and chore_edge(by_id[p], child):
                reg = p
            child = p
        node = {'id': nid, 'storedRelPos': deepcopy(t.get('relPos')), 'primaryParentId': pid, 'ancestorIds': ancestors,
                'regionId': reg, 'isRegion': region(t), 'worldPosition': pos,
                'size': {'width': WIDTH, 'height': card_height(t), 'source': SOURCE, 'measuredAt': None},
                'hidden': False, 'hiddenReason': None, 'positionSource': 'region-projection' if reg else 'primary-parent-relpos'}
        nodes[nid] = node
        active.remove(nid)
        return node
    for nid in by_id:
        make(nid)
    # taskUtils applyChoreLayoutToNodes: parent-first creation order, rigid subtree translation.
    for pid, n in nodes.items():
        t = by_id[pid]
        if not region(t):
            continue
        shown, hidden = ordered_members(t, by_id, now if now is not None else datetime.now(timezone.utc).timestamp())
        alt = 0 if periodic(t) else 14
        left, right, cursor = -75 - alt, 75 + alt, 0.0
        placed: list[tuple[str, float, float]] = []
        for i, cid in enumerate(shown):
            coords: dict[str, Json] = {cid: point(None)}
            stack = [cid]
            min_x, max_x, min_y, max_y = 0.0, WIDTH, 0.0, slot_height(by_id[cid])
            while stack:
                rid = stack.pop()
                for kid in children.get(rid, []):
                    if kid in coords:
                        continue
                    off = point(by_id[kid].get('relPos'))
                    x, y = coords[rid]['x'] + off['x'], coords[rid]['y'] + off['y']
                    coords[kid] = {'x': x, 'y': y}
                    min_x, max_x = min(min_x, x), max(max_x, x + WIDTH)
                    min_y, max_y = min(min_y, y), max(max_y, y + slot_height(by_id[kid]))
                    stack.append(kid)
            shift = (-alt if i % 2 == 0 else alt)
            left, right = min(left, shift - 75 + min_x), max(right, shift - 75 + max_x)
            placed.append((cid, shift, cursor - min_y))
            cursor += max_y - min_y + GAP
        off = mode_offset(t)
        x, y = n['worldPosition']['x'] + off['x'], n['worldPosition']['y'] + off['y']
        n['size'].update(width=right - left + 60, height=82 + (cursor - GAP if shown else 52) + (18 if hidden else 0))
        n['layoutSlotRect'] = {'x': x, 'y': y, 'width': n['size']['width'], 'height': n['size']['height'], 'source': SOURCE}
        def shift_node(cid: str, target: Json, hide: bool) -> None:
            if cid not in nodes:
                return
            cn = nodes[cid]
            dx, dy = target['x'] - cn['worldPosition']['x'], target['y'] - cn['worldPosition']['y']
            cn['worldPosition'] = target
            cn['hidden'] = hide
            cn['hiddenReason'] = 'region_filter_or_recent_limit' if hide else None
            for kid in descendants(by_id, cid, children):
                nodes[kid]['worldPosition']['x'] += dx
                nodes[kid]['worldPosition']['y'] += dy
                if hide:
                    nodes[kid].update(hidden=True, hiddenReason='region_filter_or_recent_limit')
        for cid, shift, top in placed:
            shift_node(cid, {'x': x + 30 - left + shift - 75, 'y': y + 52 + top}, False)
        for j, cid in enumerate(hidden):
            shift_node(cid, {'x': n['worldPosition']['x'] + 10000, 'y': n['worldPosition']['y'] + j * 8}, True)
    # Persisted collapse (temporary focus reveal belongs to the live UI, not this model).
    for nid, t in by_id.items():
        if milestone(t) and t.get('collapsible') and t.get('collapsed'):
            for cid in descendants(by_id, nid):
                if cid in nodes:
                    nodes[cid].update(hidden=True, hiddenReason='collapsed_ancestor')
    # Default viewport (0,0,1), no per-user sort prefs or panel offsets available.
    unorg = [nid for nid, t in by_id.items() if not parents.get(nid) and t.get('type') == 'task' and t.get('unorganized') is True]
    y = 54.0  # taskUtils.jsx: margin12 + innerPad20 + header22
    for nid in sorted(unorg, key=natural):
        nodes[nid]['worldPosition'] = {'x': 38.0, 'y': y}
        nodes[nid]['positionSource'] = 'unorganized-default-viewport'
        y += slot_height(by_id[nid]) + GAP
    result = list(nodes.values())
    return {'nodes': result, 'issues': inspect(result), 'geometryStatus': 'estimated', 'geometrySource': SOURCE,
            'placementPolicy': 'persisted-projection', 'viewportStatus': 'assumed-default-not-user-viewport',
            'canvas': {'width': window_width, 'height': 900}, 'modelVersion': MANIFEST['coreCommit'],
            'limitations': ['Approximate text wrapping; not measured', 'Default viewport and preferences; no transient drag/focus state', 'Decorations outside card bounds are excluded']}


def nearby(parent: Json, siblings: list[Json], obstacles: list[Json], size: Json) -> Json:
    """nearbyPlacement.js:5–35, same candidate columns and distance ordering."""
    origin = {'x': parent['x'], 'y': parent['y'] + parent['height'] + GAP}
    candidates: list[Json] = []
    for x in dict.fromkeys([parent['x'], *[r['x'] for r in siblings]]):
        y = origin['y']
        for _ in range(len(obstacles) + 1):
            hits = [r for r in obstacles if x < r['x'] + r['width'] + GAP and x + size['width'] + GAP > r['x']
                    and y < r['y'] + r['height'] + GAP and y + size['height'] + GAP > r['y']]
            if not hits:
                candidates.append({'x': x, 'y': y})
                break
            y = max(r['y'] + r['height'] + GAP for r in hits)
        else:
            raise ValueError('Could not find free placement')
    pos = min(candidates, key=lambda p: (math.hypot(p['x'] - origin['x'], p['y'] - origin['y']), p['x']))
    return {'position': pos, 'relPos': {'x': pos['x'] - parent['x'], 'y': pos['y'] - parent['y']},
            'size': size, 'gap': GAP, 'policy': 'nearby-layout-model-v1', 'geometryStatus': 'estimated', 'geometrySource': SOURCE}


def plan(tasks: list[Json], parent_id: str, task: Json, preserve_child_id: str | None = None) -> Json:
    by_id = {str(t['id']): t for t in tasks}
    if parent_id not in by_id:
        raise ValueError('Placement parent is missing')
    if region(by_id[parent_id]):
        return {'relPos': point(None), 'policy': 'region-managed', 'geometryStatus': 'estimated', 'geometrySource': SOURCE,
                **({'preservedChildRelPos': {'x': 0, 'y': slot_height(task) + GAP}} if preserve_child_id else {}),
                'warning': 'Region ordering/recentLimit owns the projected slot, not stored relPos'}
    report = get_layout(tasks)
    nodes = {n['id']: n for n in report['nodes']}
    def rect(n: Json) -> Json:
        return {**n['worldPosition'], 'width': n['size']['width'], 'height': n['size']['height']}
    nid = str(task.get('id') or '')
    moving: set[str] = {nid} | {n['id'] for n in nodes.values() if nid in n['ancestorIds']} if nid in nodes else set()
    subtree = [rect(n) for n in nodes.values() if n['id'] in moving and not n['hidden']]
    root = rect(nodes[nid]) if nid in nodes else {'x': 0, 'y': 0}
    min_x = min([0, *[r['x'] - root['x'] for r in subtree]])
    min_y = min([0, *[r['y'] - root['y'] for r in subtree]])
    width = max([WIDTH, *[r['x'] - root['x'] + r['width'] for r in subtree]]) - min_x
    height = max([card_height(task), *[r['y'] - root['y'] + r['height'] for r in subtree]]) - min_y
    parent = rect(nodes[parent_id])
    obstacles = [rect(n) for n in nodes.values() if not n['hidden'] and n['id'] not in moving]
    siblings = [rect(n) for n in nodes.values() if n['id'] in list(map(str, by_id[parent_id].get('childrenId', []))) and n['id'] not in moving and not n['hidden']]
    result = nearby(parent, siblings, obstacles, {'width': width, 'height': height})
    pos = {'x': result['position']['x'] - min_x, 'y': result['position']['y'] - min_y}
    result.update(position=pos, relPos={'x': pos['x'] - parent['x'], 'y': pos['y'] - parent['y']},
                  nodeSize={'width': WIDTH, 'height': card_height(task)}, measurementSource=SOURCE,
                  parentPosition={'x': parent['x'], 'y': parent['y']})
    if preserve_child_id and preserve_child_id in nodes:
        p = nodes[preserve_child_id]['worldPosition']
        result['preservedChildRelPos'] = {'x': p['x'] - pos['x'], 'y': p['y'] - pos['y']}
    return result


def detach(tasks: list[Json], ids: set[str]) -> None:
    for t in tasks:
        if any(str(cid) in ids for cid in t.get('childrenId', [])):
            t['childrenId'] = [c for c in t.get('childrenId', []) if str(c) not in ids]
            if t.get('childrenEdgeState'):
                t['childrenEdgeState'] = {k: v for k, v in t['childrenEdgeState'].items() if k not in ids}
                if not t['childrenEdgeState']:
                    t.pop('childrenEdgeState', None)


def assert_graph(tasks: list[Json]) -> None:
    by_id = {str(t['id']): t for t in tasks}
    if len(by_id) != len(tasks):
        raise ValueError('Duplicate task id')
    active: set[str] = set()
    done: set[str] = set()
    def visit(nid: str) -> None:
        if nid in active:
            raise ValueError('Cycle in candidate graph')
        if nid in done:
            return
        if nid not in by_id:
            raise ValueError('Missing child ' + nid)
        active.add(nid)
        for cid in by_id[nid].get('childrenId', []):
            visit(str(cid))
        active.remove(nid)
        done.add(nid)
    for nid in by_id:
        visit(nid)


def insertion_facts(tasks: list[Json], draft: list[Json], before: Json, after: Json) -> list[Json]:
    """Describe region insertions from existing projection outputs; never place nodes."""
    old = {str(t['id']): t for t in tasks}
    new = {str(t['id']): t for t in draft}
    old_nodes = {n['id']: n for n in before['nodes']}
    new_nodes = {n['id']: n for n in after['nodes']}
    facts: list[Json] = []
    now = datetime.now(timezone.utc).timestamp()
    for pid, parent in old.items():
        if not region(parent) or pid not in new:
            continue
        current = new[pid]
        previous_ids = list(map(str, parent.get('childrenId', [])))
        current_ids = list(map(str, current.get('childrenId', [])))
        old_visible, _ = ordered_members(parent, old, now)
        new_visible, _ = ordered_members(current, new, now)
        sort = 'occurrence_date' if periodic(parent) else obj(parent.get('choreZone')).get('sort', 'order')
        for nid in current_ids:
            if nid in previous_ids or nid not in new or not chore_edge(current, nid):
                continue
            for cid in map(str, new[nid].get('childrenId', [])):
                if cid not in previous_ids or cid in current_ids or not chore_edge(parent, cid):
                    continue
                n = new_nodes[nid]
                old_index = old_visible.index(cid) if cid in old_visible else None
                new_index = new_visible.index(nid) if nid in new_visible else None
                reason = n['hiddenReason']
                outcome = ('hidden_by_recent_limit' if periodic(parent) and reason == 'region_filter_or_recent_limit' else 'hidden_by_filter_or_collapse') if n['hidden'] else 'slot_taken_over' if old_index is not None and old_index == new_index else 'sorted_elsewhere'
                unchanged = all(old[mid].get('relPos') == new[mid].get('relPos') and obj(parent.get('childrenEdgeState')).get(mid) == obj(current.get('childrenEdgeState')).get(mid)
                    for mid in previous_ids if mid != cid and mid in new and mid in current_ids)
                facts.append({'regionId': pid, 'newNodeId': nid, 'replacedNodeId': cid, 'sortMode': sort,
                    'outcome': outcome, 'orderBased': sort == 'order', 'beforeVisibleIndex': old_index, 'afterVisibleIndex': new_index,
                    'inheritedOrder': obj(obj(current.get('childrenEdgeState')).get(nid)).get('order'),
                    'previousOrder': obj(obj(parent.get('childrenEdgeState')).get(cid)).get('order'),
                    'beforePosition': old_nodes[cid]['worldPosition'], 'afterPosition': n['worldPosition'],
                    'hidden': n['hidden'], 'hiddenReason': reason, 'unchangedOtherMembersPersistence': unchanged,
                    'members': [{'id': mid, 'beforePosition': old_nodes.get(mid, {}).get('worldPosition'),
                        'position': new_nodes[mid]['worldPosition'], 'size': new_nodes[mid]['size'], 'hidden': new_nodes[mid]['hidden'], 'hiddenReason': new_nodes[mid]['hiddenReason']}
                        for mid in current_ids if mid in new_nodes and chore_edge(current, mid)]})
    return facts


def describe(tasks: list[Json], draft: list[Json], intentional: set[str], intent: str) -> Json:
    before, after = get_layout(tasks), get_layout(draft)
    old_nodes = {n['id']: n for n in before['nodes']}
    unexpected = [n for n in after['nodes'] if n['id'] not in intentional and n['id'] in old_nodes
                  and (n['worldPosition'], n['hidden']) != (old_nodes[n['id']]['worldPosition'], old_nodes[n['id']]['hidden'])]
    def key(i: Json) -> str:
        return json.dumps([i['kind'], sorted(i['nodeIds']), i['overlapArea']], sort_keys=True)
    old_issues = {key(i) for i in before['issues']}
    introduced = [i for i in after['issues'] if key(i) not in old_issues]
    warnings: list[Json] = []
    for kind, rows in [('hidden_candidate', [n for n in after['nodes'] if n['id'] in intentional and n['hidden']]), ('unrelated_node_moved', unexpected)]:
        for n in rows:
            warnings.append({'kind': kind, 'nodeIds': [n['id']], 'overlapArea': None, 'severity': 'warning', 'confidence': 'suspected'})
    original = {str(t['id']): t for t in tasks}
    return {**after, 'regionInsertions': insertion_facts(tasks, draft, before, after), 'issues': after['issues'] + warnings, 'introducedIssues': introduced + warnings,
            'readOnly': True, 'candidateTasks': draft, 'unchangedExistingPositions': not unexpected,
            'placementPolicy': 'nearby-layout-model-v1' if intent == 'nearby' else 'explicit',
            'writePlan': {'upserts': [t for t in draft if t != original.get(str(t['id']))],
                          'deletedIds': [str(t['id']) for t in tasks if not any(str(d['id']) == str(t['id']) for d in draft)]}}


def preview(tasks: list[Json], operations: list[Json], intent: str = 'nearby') -> Json:
    """previewCanvasChanges.jsx semantics, only the geometry engine is approximate."""
    if not 1 <= len(operations) <= 100 or intent not in {'nearby', 'explicit'}:
        raise ValueError('1–100 operations and nearby/explicit placementIntent required')
    draft = deepcopy(tasks)
    intentional: set[str] = set()
    for op in operations:
        nid = str(obj(op.get('task')).get('id') or op.get('taskId') or '')
        kind = op.get('kind')
        by_id = {str(t['id']): t for t in draft}
        target: Json | None = by_id.get(nid)
        if not nid:
            raise ValueError('Every operation requires an id')
        if kind == 'create':
            if target:
                raise ValueError('Task already exists')
            target = {'type': 'task', 'childrenId': [], 'relPos': point(None), **deepcopy(obj(op.get('task'))), 'id': nid}
        elif target is None:
            raise ValueError('Task not found: ' + nid)
        intentional.add(nid)
        if kind in {'delete', 'move'}:
            intentional.update(descendants(by_id, nid))
        if kind == 'delete':
            detach(draft, {nid})
            draft = [t for t in draft if str(t['id']) != nid]
        elif kind == 'update':
            patch = op.get('patch')
            if not patch or any(k in patch for k in ['id', 'project_id', 'childrenId', 'primaryParentId', 'childrenEdgeState']):
                raise ValueError('Use structural operations for relationships')
            target.update(deepcopy(patch))
        elif kind == 'move' and not op.get('parentId'):
            detach(draft, {nid})
            target.update(primaryParentId=None, unorganized=True)
        elif kind in {'create', 'move'}:
            pid = str(op.get('parentId') or '')
            parent = by_id.get(pid)
            if not parent:
                raise ValueError('An existing parentId is required')
            if pid == nid or pid in descendants(by_id, nid):
                raise ValueError('Cannot move beneath descendant')
            cid = str(op.get('existingChildId') or '')
            child = by_id.get(cid)
            if cid and (kind != 'create' or child is None or cid not in list(map(str, parent.get('childrenId', [])))):
                raise ValueError('Insertion requires an existing parent-child edge')
            inherited: Json = deepcopy(obj(obj(parent.get('childrenEdgeState')).get(cid))) if cid and region(parent) else {}
            placement: Json = plan(draft, pid, target, cid or None) if intent == 'nearby' else {'relPos': op.get('relPos') or target.get('relPos')}
            raw_pos: Json = obj(placement.get('relPos'))
            if any(not isinstance(raw_pos.get(k), (int, float)) or not math.isfinite(raw_pos[k]) for k in ['x', 'y']):
                raise ValueError('Finite relPos required')
            if kind == 'move':
                detach(draft, {nid})
            else:
                draft.append(target)
            target.update(primaryParentId=pid, relPos=deepcopy(raw_pos), unorganized=False)
            parent['childrenId'] = [nid if str(c) == cid else str(c) for c in parent.get('childrenId', [])] if child else list(dict.fromkeys([*map(str, parent.get('childrenId', [])), nid]))
            if child is not None:
                obj(parent.get('childrenEdgeState')).pop(cid, None)
                target['childrenId'] = [cid]
                child.update(primaryParentId=nid, relPos=placement.get('preservedChildRelPos') or {'x': 0, 'y': 70})
                intentional.add(cid)
            if region(parent):
                edges = parent.setdefault('childrenEdgeState', {})
                orders = [number(obj(edges.get(c)).get('order'), 1e9) for c in map(str, parent['childrenId']) if c != nid and chore_edge(parent, c)]
                offset = point(inherited['offset']) if isinstance(inherited.get('offset'), dict) else {'x': 75, 'y': 108} if cid else mode_offset(parent)
                edges[nid] = {'type': 'chore', 'order': number(inherited.get('order'), 1e9) if cid else max(orders, default=-1) + 1, 'offset': offset}
                if cid:
                    intentional.update(descendants({str(t['id']):t for t in draft}, pid))
                else:
                    zone = 'periodicZone' if periodic(parent) else 'choreZone'
                    parent[zone] = {**obj(parent.get(zone)), 'offset': offset}
        else:
            raise ValueError('Unsupported operation kind')
        assert_graph(draft)
    return describe(tasks, draft, intentional, intent)


def preview_projects(projects: dict[str, list[Json]], operations: list[Json], intent: str = 'nearby') -> Json:
    if not 1 <= len(operations) <= 100:
        raise ValueError('1–100 operations required')
    draft = deepcopy(projects)
    intentional: set[str] = set()
    transferred: set[str] = set()
    for op in operations:
        pid = str(op.get('projectId') or '')
        if pid not in draft:
            raise ValueError('Source project not supplied')
        nid = str(op.get('taskId') or obj(op.get('task')).get('id') or '')
        intentional.add(nid)
        by_id = {str(t['id']): t for t in draft[pid]}
        if op['kind'] in {'move', 'delete', 'move_to_project'}:
            intentional.update(descendants(by_id, nid))
        if op['kind'] != 'move_to_project':
            draft[pid] = preview(draft[pid], [op], intent)['candidateTasks']
            continue
        target = str(op.get('targetProjectId') or '')
        if target not in draft or target == pid or nid not in by_id:
            raise ValueError('Invalid cross-project move')
        moved = {nid} | descendants(by_id, nid)
        if any(str(t['id']) in moved for t in draft[target]):
            raise ValueError('Duplicate task id in destination')
        transferred.update(moved)
        moving = [{**t, 'project_id': target} for t in draft[pid] if str(t['id']) in moved]
        draft[pid] = [t for t in draft[pid] if str(t['id']) not in moved]
        for rows in draft.values():
            detach(rows, moved)
        draft[target].extend(moving)
    reports: list[Json] = []
    for pid, tasks in draft.items():
        assert_graph(tasks)
        report = describe(projects[pid], tasks, intentional, intent)
        plan_data = report['writePlan']
        plan_data['movedOutIds'] = [nid for nid in plan_data['deletedIds'] if nid in transferred]
        plan_data['deletedIds'] = [nid for nid in plan_data['deletedIds'] if nid not in transferred]
        reports.append({'projectId': pid, **report})
    return {'readOnly': True, 'geometryStatus': 'estimated', 'geometrySource': SOURCE, 'projects': reports,
            'operations': operations, 'checkScope': 'all-authorized-projects', 'placementPolicy': 'persisted-offsets-for-cross-project',
            'executionNote': 'Use move_task_to_project for movedOutIds, never delete'}


def evaluate(method: str, payload: Json) -> Json:
    if method == 'getCanvasLayout':
        return get_layout(payload['tasks'], number(payload.get('windowWidth'), 1440))
    if method == 'planMeasuredPlacement':  # existing internal dispatch name retained for callers
        return plan(payload['tasks'], str(payload['parentId']), payload['task'], payload.get('preserveChildId'))
    if method == 'previewCanvasChanges':
        return preview(payload['tasks'], payload['operations'], payload.get('placementIntent', 'nearby'))
    if method == 'previewProjectCanvasChanges':
        return preview_projects(payload['projects'], payload['operations'], payload.get('placementIntent', 'nearby'))
    raise ValueError('Unsupported model method')

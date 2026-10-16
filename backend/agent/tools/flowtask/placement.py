"""Use the core's real DOM measurer and single placement implementation.

No Python height estimator or alternate layout algorithm. Build the offline
bundle with FlopsWeb yarn build; failure stops the write rather than reverting
to the old sibling-count offset. Browser service owns process isolation.
"""
import json
from pathlib import Path
from typing import Any, cast

from agent.tools.browser_service.client import get_client

_BUNDLE_DIR = Path(__file__).resolve().parents[4] / 'FlopsWeb/dist/task-placement'


async def plan_task_placement(tasks: list[dict[str, Any]], parent_id: str,
                              task: dict[str, Any], *, preserve_child_id: str | None = None) -> dict[str, Any]:
    return await evaluate_geometry('planMeasuredPlacement', {'tasks': tasks, 'parentId': parent_id, 'task': task,
        'regionMember': True, 'preserveChildId': preserve_child_id})


async def evaluate_geometry(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    if method not in {'planMeasuredPlacement', 'getCanvasLayout', 'previewCanvasChanges'}:
        raise ValueError('Unsupported geometry method')
    js = (_BUNDLE_DIR / 'placement.js').read_text()
    css = (_BUNDLE_DIR / 'placement.css').read_text()
    encoded = json.dumps(payload, ensure_ascii=True)
    response = await get_client().session([
        {'action': 'evaluate', 'js': "() => { const s=document.createElement('style'); s.textContent="
         + json.dumps(css) + "; document.head.appendChild(s); }"},
        {'action': 'evaluate', 'js': '() => { ' + js + '; window.__placement = FlowtaskPlacement; }'},
        {'action': 'evaluate', 'js': 'async () => window.__placement.' + method + '(' + encoded + ')'},
    ], opts={'locale': 'zh-CN', 'timeout_ms': 20000}, timeout=40)
    raw_rows: Any = response.get('results')
    if not isinstance(raw_rows, list):
        raise RuntimeError('Task DOM placement failed; task was not written')
    rows = cast(list[Any], raw_rows)
    if len(rows) != 3 or not all(isinstance(row, dict) and cast(dict[str, Any], row).get('ok') for row in rows):
        raise RuntimeError('Task DOM placement failed; task was not written')
    result: Any = rows[-1].get('value')
    if not isinstance(result, dict):
        raise RuntimeError('Task placement returned no coordinates')
    placement = cast(dict[str, Any], result)
    if method == 'planMeasuredPlacement' and not isinstance(placement.get('relPos'), dict):
        raise RuntimeError('Task placement returned no coordinates')
    return placement

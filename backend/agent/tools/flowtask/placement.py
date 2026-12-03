"""Default geometry uses the approximate Python layout model.

Only explicit screenshot review uses the optional version-checked DOM renderer.
No client or browser service is needed for placement, queries or previews.
"""
import asyncio
import json
import hashlib
import subprocess
from pathlib import Path
from typing import Any, cast


_BUNDLE_DIR = Path(__file__).resolve().parents[4] / 'FlopsWeb/dist/task-placement'


async def plan_task_placement(tasks: list[dict[str, Any]], parent_id: str,
                              task: dict[str, Any], *, preserve_child_id: str | None = None) -> dict[str, Any]:
    return await evaluate_geometry('planMeasuredPlacement', {'tasks': tasks, 'parentId': parent_id, 'task': task,
        'regionMember': True, 'preserveChildId': preserve_child_id})


def load_renderer() -> tuple[str, str, dict[str, Any]]:
    """Fail closed on stale/mixed build artifacts; no task data is accessed here."""
    manifest = cast(dict[str, Any], json.loads((_BUNDLE_DIR / 'manifest.json').read_text()))
    js = (_BUNDLE_DIR / 'placement.js').read_text()
    css = (_BUNDLE_DIR / 'placement.css').read_text()
    for content, key in ((js, 'bundleSha256'), (css, 'cssSha256')):
        if hashlib.sha256(content.encode()).hexdigest() != manifest.get(key):
            raise RuntimeError('Geometry renderer artifact hash mismatch; rebuild FlopsWeb')
    expected = subprocess.check_output(['git', 'rev-parse', 'HEAD:FlopsWeb/src/flowtask-core'],
        cwd=_BUNDLE_DIR.parents[2], text=True).strip()
    if manifest.get('coreCommit') != expected:
        raise RuntimeError('Geometry renderer core version differs from deployed gitlink; rebuild FlopsWeb')
    return js, css, manifest


def _prepare_renderer_steps(
    method: str,
    payload: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run blocking renderer disk/hash/git verification and step encoding as one unit."""
    js, css, manifest = load_renderer()
    encoded = json.dumps(payload, ensure_ascii=True)
    steps: list[dict[str, Any]] = [
        {'action': 'evaluate', 'js': "() => { const s=document.createElement('style'); s.textContent="
         + json.dumps(css) + "; document.head.appendChild(s); }"},
        {'action': 'evaluate', 'js': '() => { ' + js + '; window.__placement = FlowtaskPlacement; }'},
        {'action': 'evaluate', 'js': 'async () => window.__placement.' + method + '(' + encoded + ')'},
    ]
    if method == 'prepareCanvasScreenshot':
        steps.append({'action': 'screenshot', 'quality': 85})
    return steps, manifest


async def evaluate_geometry(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    if method not in {'planMeasuredPlacement', 'getCanvasLayout', 'previewCanvasChanges', 'previewProjectCanvasChanges', 'prepareCanvasScreenshot'}:
        raise ValueError('Unsupported geometry method')
    if method != 'prepareCanvasScreenshot':
        from .layout_model import evaluate
        return evaluate(method, payload)
    from agent.tools.browser_service.client import get_client
    steps, manifest = await asyncio.to_thread(_prepare_renderer_steps, method, payload)
    screenshot = method == 'prepareCanvasScreenshot'
    response = await get_client().session(steps, opts={'locale':'zh-CN', 'timeout_ms':30000,
        'offline':True, 'viewport':{'width':1440,'height':900}}, timeout=60)
    raw_rows: Any = response.get('results')
    if not isinstance(raw_rows, list):
        raise RuntimeError('Geometry measurement failed; no verified layout is available')
    rows = cast(list[Any], raw_rows)
    if len(rows) != len(steps) or not all(isinstance(row, dict) and cast(dict[str, Any], row).get('ok') for row in rows):
        raise RuntimeError('Geometry measurement failed; no verified layout is available')
    result: Any = rows[2].get('value')
    if not isinstance(result, dict):
        raise RuntimeError('Task placement returned no coordinates')
    placement = cast(dict[str, Any], result)
    placement['rendererVersion'] = manifest
    if screenshot:
        placement['imageDataUrl'] = rows[3]['value']
    return placement

"""Authorized, read-only full-project geometry and post-write receipts.

Never turn a successful write into a failure because its later measurement
failed. Pagination only slices the report AFTER whole-project collision checks.
"""
from functools import wraps
import hashlib
import json
from typing import Any, Awaitable, Callable, cast
from .client import get_tasks_from_flowtask
from .placement import evaluate_geometry


def base_hash(tasks: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(sorted(tasks, key=lambda t: str(t['id'])),
        sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


async def read_project(user_id: str, project_id: str) -> list[dict[str, Any]]:
    from .tools import assert_project_access
    pid = await assert_project_access(user_id, project_id)
    # Ownership was checked; do NOT restrict geometry to tasks assigned to caller.
    rows = await get_tasks_from_flowtask('', '', project_id=pid, include_archived=True)
    return [t for t in rows if str(t.get('project_id')) == pid]


def page_report(report: dict[str, Any], tasks: list[dict[str, Any]], cursor: str | None, limit: int) -> dict[str, Any]:
    digest = base_hash(tasks)
    offset = 0
    if cursor:
        revision, value = cursor.split(':', 1)
        if revision != digest:
            raise ValueError('Layout changed; restart pagination without cursor')
        offset = int(value)
        if offset < 0: raise ValueError('Invalid cursor')
    limit = max(1, min(int(limit), 100))
    nodes = sorted(report['nodes'], key=lambda n: str(n['id']))
    issues = sorted(report['issues'], key=lambda i: (i['kind'], tuple(i['nodeIds'])))
    # Nodes and issues use separate offsets to avoid silently dropping issues.
    return {**report, 'nodes': nodes[offset:offset + limit], 'issues': issues[offset:offset + limit],
        'baseHash': digest, 'totalNodes': len(nodes), 'totalIssues': len(issues), 'checkedNodeCount': len(nodes),
        'checkScope': 'whole-project', 'hasMore': offset + limit < max(len(nodes), len(issues)),
        'nextCursor': f'{digest}:{offset + limit}' if offset + limit < max(len(nodes), len(issues)) else None}


async def get_canvas_layout_handler(user_id: str, access_token: str, *, project_id: str,
                                    cursor: str | None = None, limit: int = 30) -> dict[str, Any]:
    try:
        tasks = await read_project(user_id, project_id)
        report = await evaluate_geometry('getCanvasLayout', {'tasks': tasks})
        return {'success': True, 'projectId': project_id, 'layoutImpact': page_report(report, tasks, cursor, limit)}
    except Exception as exc:
        return {'success': False, 'geometryStatus': 'pending', 'error': str(exc)}


def with_layout_impact(handler: Callable[..., Awaitable[dict[str, Any]]]) -> Callable[..., Awaitable[dict[str, Any]]]:
    @wraps(handler)
    async def wrapped(user_id: str, access_token: str, **kwargs: Any) -> dict[str, Any]:
        from .tools import load_owned_task
        expected = kwargs.pop('expected_layout_hashes', None)
        before: dict[str, list[dict[str, Any]]] = {}
        snapshot_error = None
        try:
            pids = {str(kwargs[k]) for k in ('project_id', 'target_project_id') if kwargs.get(k)}
            for key in ('task_id', 'parent_task_id', 'existing_child_id'):
                if kwargs.get(key):
                    task = await load_owned_task(user_id, access_token, str(kwargs[key]))
                    pids.add(str(task['project_id']))
            for pid in pids: before[pid] = await read_project(user_id, pid)
        except Exception as exc:
            snapshot_error = str(exc)
        if expected is not None:
            if snapshot_error or not isinstance(expected, dict) or not before or any(
                cast(dict[str, Any], expected).get(pid) != base_hash(rows) for pid, rows in before.items()):
                return {'success': False, 'error': 'Layout changed or incomplete expected_layout_hashes; preview again', 'writePerformed': False}
        result = await handler(user_id, access_token, **kwargs)
        if not result.get('success'): return result
        reports: list[dict[str, Any]] = []
        try:
            if snapshot_error: raise RuntimeError(snapshot_error)
            pids = set(before)
            for key in ('project_id', 'target_project_id'):
                if result.get(key): pids.add(str(result[key]))
            if not pids: raise RuntimeError('Project not resolved for receipt')
            for pid in sorted(pids):
                tasks = await read_project(user_id, pid)
                report = await evaluate_geometry('getCanvasLayout', {'tasks': tasks})
                old = {str(t['id']): t for t in before.get(pid, [])}
                now = {str(t['id']): t for t in tasks}
                report['changedIds'] = sorted(k for k in old.keys() | now.keys() if old.get(k) != now.get(k))
                report['removedIds'] = sorted(old.keys() - now.keys())
                if result.get('inserted_before_task_id'):
                    from .layout_model import insertion_facts
                    prior = await evaluate_geometry('getCanvasLayout', {'tasks': list(old.values())})
                    report['regionInsertions'] = insertion_facts(list(old.values()), tasks, prior, report)
                    def issue_key(issue: dict[str, Any]) -> str:
                        return json.dumps([issue['kind'], sorted(issue['nodeIds']), issue.get('overlapArea')])
                    old_issues = {issue_key(issue) for issue in prior['issues']}
                    report['introducedIssues'] = [issue for issue in report['issues'] if issue_key(issue) not in old_issues]
                    for insertion in report['regionInsertions']:
                        if insertion['hidden']:
                            report['introducedIssues'].append({'kind': 'hidden_candidate', 'nodeIds': [insertion['newNodeId']],
                                'overlapArea': None, 'severity': 'warning', 'confidence': 'suspected'})
                if report['removedIds']:
                    prior = await evaluate_geometry('getCanvasLayout', {'tasks': list(old.values())})
                    removed = set(report['removedIds'])
                    report['removedNodes'] = [{**n, 'state': 'removed', 'geometryTime': 'before-write'}
                        for n in prior['nodes'] if n['id'] in removed]
                # Entire project is the conservative impact superset: descendants
                # and external neighbors are never omitted from collision checking.
                report['placementPolicy'] = result.get('placement', {}).get('policy', 'persisted-projection')
                reports.append({'projectId': pid, **page_report(report, tasks, None, 30)})
            result['layoutImpact'] = {'geometryStatus': 'estimated', 'geometrySource': 'layout-model-v1', 'projects': reports,
                'scope': 'whole-project-superset', 'verification': 'approximate Python model; not measured, not user viewport'}
        except Exception as exc:
            result['layoutImpact'] = {'geometryStatus': 'pending', 'issues': None, 'error': str(exc),
                'writeSucceeded': True, 'retry': 'get_canvas_layout; do not repeat the write'}
        return result
    return wrapped


TOOL_GET_CANVAS_LAYOUT: dict[str, Any] = {'type': 'function', 'function': {
    'name': 'get_canvas_layout', 'description': '只读全项目画布几何。先全图检测再分页；读取全部页后再下结论。layout-model-v1是Python近似模型，不是实测或用户实时视口；pending不能当成无重叠。',
    'parameters': {'type': 'object', 'properties': {'project_id': {'type': 'string'},
        'cursor': {'type': 'string'}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}}, 'required': ['project_id']}}}


async def preview_canvas_changes_handler(user_id: str, access_token: str, *, project_id: str,
        baseHash: str, operations: list[dict[str, Any]], placementIntent: str = 'nearby',
        projectHashes: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        tasks = await read_project(user_id, project_id)
        if base_hash(tasks) != baseHash:
            return {'success': False, 'error': 'Stale baseHash; read layout again', 'readOnly': True}
        if not operations or len(operations) > 100:
            raise ValueError('1–100 operations required')
        if any(op.get('kind') == 'move_to_project' or op.get('projectId', project_id) != project_id for op in operations):
            ids = {project_id}
            for op in operations:
                ids.add(str(op.get('projectId') or project_id))
                if op.get('kind') == 'move_to_project': ids.add(str(op.get('targetProjectId') or ''))
            projects = {project_id: tasks}
            for pid in sorted(ids - {project_id}):
                projects[pid] = await read_project(user_id, pid)
                if not projectHashes or projectHashes.get(pid) != base_hash(projects[pid]):
                    raise ValueError('Missing or stale projectHashes; read every project layout first')
            preview = await evaluate_geometry('previewProjectCanvasChanges', {'projects': projects,
                'operations': [{**op, 'projectId': op.get('projectId') or project_id} for op in operations], 'placementIntent': placementIntent})
            for report in preview['projects']:
                report.pop('candidateTasks', None)
                report['baseHash'] = base_hash(projects[report['projectId']])
        else:
            preview = await evaluate_geometry('previewCanvasChanges', {'tasks': tasks, 'operations': operations, 'placementIntent': placementIntent})
        # No add/update/delete API calls: the write plan remains a proposal.
        preview.pop('candidateTasks', None)
        return {'success': True, 'readOnly': True, 'baseHash': baseHash, 'layoutImpact': preview}
    except Exception as exc:
        return {'success': False, 'readOnly': True, 'geometryStatus': 'pending', 'error': str(exc)}


TOOL_PREVIEW_CANVAS_CHANGES: dict[str, Any] = {'type': 'function', 'function': {
    'name': 'preview_canvas_changes', 'description': '只读写前预览，先get_canvas_layout取得baseHash。create/update/move/delete及move_to_project草案，不自动提交。跨项目必须提供projectHashes并分别鉴权；普通边中插用existingChildId。不把预览当写入成功。',
    'parameters': {'type': 'object', 'properties': {
        'project_id': {'type': 'string'}, 'baseHash': {'type': 'string'},
        'projectHashes': {'type':'object','additionalProperties':{'type':'string'},'description':'Other participating project IDs to baseHash, required for cross-project previews'},
        'placementIntent': {'type': 'string', 'enum': ['nearby', 'explicit']},
        'operations': {'type': 'array', 'maxItems': 100, 'items': {'type': 'object', 'properties': {
            'kind': {'type': 'string', 'enum': ['create','update','move','delete','move_to_project']},
            'taskId': {'type': 'string'}, 'task': {'type': 'object', 'description': 'create: include a unique temporary id and title'},
            'projectId': {'type':'string'}, 'targetProjectId': {'type':'string'}, 'existingChildId': {'type':'string'},
            'parentId': {'type': 'string'}, 'patch': {'type': 'object'}, 'relPos': {'type': 'object'}}, 'required': ['kind']}}
    }, 'required': ['project_id','baseHash','operations']}}}


async def get_canvas_screenshot_handler(user_id: str, access_token: str, *, project_id: str,
        baseHash: str | None = None) -> dict[str, Any]:
    """Explicit image review using the same authorized, offline renderer. No task writes."""
    try:
        import asyncio
        import base64
        import uuid
        tasks = await read_project(user_id, project_id)
        digest = base_hash(tasks)
        if baseHash is not None and baseHash != digest:
            return {'success': False, 'readOnly': True, 'error': 'Stale baseHash; read layout again'}
        result = await evaluate_geometry('prepareCanvasScreenshot', {'tasks': tasks})
        data_url = str(result.pop('imageDataUrl'))
        if not data_url.startswith('data:image/jpeg;base64,'):
            raise ValueError('Renderer returned invalid screenshot')
        body = base64.b64decode(data_url.split(',', 1)[1], validate=True)
        filename = f'canvas-{uuid.uuid4().hex}.jpg'
        from infra.flow_upload.cos_upload import bytes_to_cos_url
        url = await asyncio.to_thread(bytes_to_cos_url, body,
            folder_name=f'CHAT_FILES/{user_id}/canvas-review', object_name=filename, content_type='image/jpeg')
        return {**result, 'success':True, 'readOnly':True, 'projectId':project_id, 'baseHash':digest,
            'kind':'image', 'url':url, 'filename':filename, 'mime_type':'image/jpeg',
            'width':1440, 'height':900, 'displayed_bytes':len(body), 'resized':False}
    except Exception as exc:
        return {'success':False, 'readOnly':True, 'geometryStatus':'pending', 'error':str(exc)}


TOOL_GET_CANVAS_SCREENSHOT: dict[str, Any] = {'type':'function', 'function':{
    'name':'get_canvas_screenshot',
    'description':'按需只读画布截图（同版本离线FlowChart，不是用户实时屏幕）。先用几何回执检查，大图截图不能替代全图碰撞检查。仅显式调用时生成图片。',
    'parameters':{'type':'object','properties':{'project_id':{'type':'string'},'baseHash':{'type':'string'}},'required':['project_id']}}}

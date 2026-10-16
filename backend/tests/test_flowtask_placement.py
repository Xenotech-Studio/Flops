"""Opt-in real APIs + isolated Redis + Python model; Chromium is only the test oracle.

Run after FlopsWeb build with FLOWTASK_PLACEMENT_E2E=1. Authentication membership
and optional upload registration are isolated; task endpoints, writes, agent
handlers, core geometry and node measurements are production code.
"""
import ast
import asyncio
import importlib.util
import json
import hashlib
import subprocess
import logging
import os
from pathlib import Path
import re
import sys
import types
import typing
import unicodedata
import uuid
from collections import defaultdict
from functools import wraps
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, unquote

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / 'backend/agent/tools/flowtask'
BUNDLE = ROOT / 'FlopsWeb/dist/task-placement'


def load_defs(path, env, names=None):
    tree = ast.parse(path.read_text())
    body = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and (names is None or n.name in names)]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), 'exec'), env)


@pytest.mark.skipif(os.environ.get('FLOWTASK_PLACEMENT_E2E') != '1', reason='requires built placement bundle and Chromium')
def test_real_api_model_placement(monkeypatch):
    server_root = ROOT.parent / 'flowtaskserver'
    monkeypatch.syspath_prepend(str(server_root))
    # This checkout does not include the optional flow_upload submodule. Task
    # APIs do not use it; do not connect real upload services in tests.
    upload = types.ModuleType('flow_upload'); upload.file_to_url = lambda *a, **kw: None
    upload_http = types.ModuleType('flow_upload.http')
    upload_http.register_upload_routes = lambda *a, **kw: None
    upload_http.ObjectKeyContext = object
    monkeypatch.setitem(sys.modules, 'flow_upload', upload)
    monkeypatch.setitem(sys.modules, 'flow_upload.http', upload_http)
    spec = importlib.util.spec_from_file_location('placement_api_server', server_root / 'server.py')
    server = importlib.util.module_from_spec(spec); spec.loader.exec_module(server)
    # Root conftest redirects every Redis connection to a disposable socket.
    assert 'flops-tests-' in server.redis_client.connection_pool.connection_kwargs['path']
    asyncio.run(run_api_cases(server))


async def run_api_cases(server):
    from playwright.async_api import async_playwright
    projects = set()
    records = {}
    parents = {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://isolated-task-server') as api:
        async def call(method, path, **kwargs):
            response = await api.request(method, path, **kwargs)
            response.raise_for_status()
            return response.json()

        await call('POST', '/api/user', json={'id': 'placement-test-user', 'name': 'Placement test'})

        async def tasks(_uid='', _token='', project_id=None, **kwargs):
            return await call('GET', '/api/tasks', params={'project_id': project_id, 'include_archived': '1'})

        async def task_by_id(tid):
            result = await call('GET', '/api/tasks', params={'task_id': tid})
            return result[0] if isinstance(result, list) and result else result

        async def project_set(_uid): return set(projects)
        async def project_list(*args, **kwargs): return [{'id': p, 'name': p} for p in projects]
        async def add(body): return await call('POST', '/api/add_task', json=body)
        async def update(body): return await call('POST', '/api/update_tasks', json=body)
        async def allocate(count=1): return (await call('GET', '/api/allocate_task_ids', params={'count': count}))['ids']

        env = dict(vars(typing), re=re, unicodedata=unicodedata, uuid=uuid, defaultdict=defaultdict,
                   datetime=datetime, timezone=timezone, timedelta=timedelta, urlparse=urlparse, unquote=unquote,
                   logger=logging.getLogger(__name__), _UNSET=object(), _CREATE_ALLOWED_TYPES=('task', 'milestone'),
                   truncate_tool_output=lambda x: x, _fetch_user_flowtask_project_id_set=project_set,
                   get_projects_from_flowtask=project_list, get_tasks_from_flowtask=tasks,
                   get_task_by_id_from_flowtask=task_by_id, add_task_in_flowtask=add,
                   update_task_in_flowtask=update, allocate_task_ids_from_flowtask=allocate)
        load_defs(TOOLS / 'tools.py', env)
        current_default = env['_default_new_task_relpos']

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='chrome', headless=True)
            class Session:
                async def session(self, steps, **kwargs):
                    page = await browser.new_page()
                    try:
                        return {'results': [{'ok': True, 'value': await page.evaluate(step['js'])} for step in steps]}
                    finally:
                        await page.close()
            package=types.ModuleType('placement_model_api');package.__path__=[str(TOOLS)]
            sys.modules['placement_model_api']=package
            placement_env = dict(vars(typing), __package__='placement_model_api', json=json, hashlib=hashlib, subprocess=subprocess, _BUNDLE_DIR=BUNDLE, get_client=lambda: Session())
            load_defs(TOOLS / 'placement.py', placement_env)
            env['plan_task_placement'] = placement_env['plan_task_placement']
            page = await browser.new_page()
            await page.add_style_tag(content=(BUNDLE / 'placement.css').read_text())
            await page.add_script_tag(content=(BUNDLE / 'placement.js').read_text())

            async def measure(rows):
                return await page.evaluate('tasks => FlowtaskPlacement.measurePlacementNodes(tasks)', rows)

            facts = await page.evaluate('() => FlowtaskPlacement.getCanvasLayout({tasks:[{id: \"parent\", title: \"Parent\", type: \"task\", childrenId: [], relPos: {x: 0, y: 0}}]})')
            assert facts['geometryStatus'] == 'measured'
            assert facts['nodes'][0]['size']['height'] > 0
            assert facts['nodes'][0]['size']['source'] == 'measured'

            async def create(pid, title, parent=None):
                result = await env['create_task_handler']('placement-test-user', '', project_id=pid,
                                                        title=title, parent_task_id=parent)
                assert result.get('success'), result
                return result

            try:
                for policy in ('before', 'after'):
                    pid = 'placement-' + policy + '-' + uuid.uuid4().hex
                    projects.add(pid)
                    await call('POST', '/api/project', json={'id': pid, 'name': pid, 'users': ['placement-test-user']})
                    if policy == 'before':
                        # Exact old ordinary-child formula; only this strategy
                        # is swapped, all API/handler paths stay identical.
                        async def old(parent, child, x, y, **kwargs):
                            n = len([c for c in (parent or {}).get('childrenId', []) if c is not None])
                            return {'relPos': {'x': n * 240.0, 'y': 70.0 if parent else 0.0}, 'policy': 'old'}
                        env['_default_new_task_relpos'] = old
                    else:
                        env['_default_new_task_relpos'] = current_default
                    parent = await create(pid, 'Parent task with a longer title to measure before adding children')
                    parents[policy] = (pid, parent['task_id'])
                    steps = []
                    for k in range(1, 11):
                        before = await tasks(project_id=pid)
                        coordinates = {t['id']: t['relPos'] for t in before}
                        child = await create(pid, f'Child {k}', parent['task_id'])
                        after = await tasks(project_id=pid)
                        assert all(t['relPos'] == coordinates[t['id']] for t in after if t['id'] in coordinates)
                        rects = await measure(after)
                        current = next(r for r in rects if r['id'] == child['task_id'])
                        steps.append({'k': k, 'stored': next(t['relPos'] for t in after if t['id'] == child['task_id']),
                                      'measured': current})
                        if policy == 'after':
                            assert not overlaps(rects), overlaps(rects)
                    records[policy] = {'steps': steps, 'overlaps': overlaps(await measure(await tasks(project_id=pid)))}

                # Add to a parent whose ten existing children were placed by
                # the old strategy. Preserve their world AND stored positions.
                old_pid, old_parent = parents['before']
                old_rows = await tasks(project_id=old_pid)
                old_rects = {r['id']: r for r in await measure(old_rows)}
                extra = await create(old_pid, 'New child beside old siblings', old_parent)
                new_rows = await tasks(project_id=old_pid)
                new_rects = {r['id']: r for r in await measure(new_rows)}
                for t in old_rows:
                    assert next(n['relPos'] for n in new_rows if n['id'] == t['id']) == t['relPos']
                    assert new_rects[t['id']] == old_rects[t['id']]
                new_rect = new_rects[extra['task_id']]
                assert all(not overlaps([new_rect, r]) for r in old_rects.values())
                records['after_many_old_siblings'] = {'placement': extra['placement'], 'unchanged_nodes': len(old_rows)}

                # Explicit reparent: only the moving card may change world position.
                pid, root_id = parents['after']
                rows = await tasks(project_id=pid)
                child_ids = next(t['childrenId'] for t in rows if t['id'] == root_id)
                moving_id, target_id = child_ids[0], child_ids[-1]
                before_rects = {r['id']: r for r in await measure(rows)}
                moved = await env['move_task_handler']('placement-test-user', '', task_id=moving_id, parent_task_id=target_id)
                assert moved.get('success'), moved
                after_rects = {r['id']: r for r in await measure(await tasks(project_id=pid))}
                assert all(after_rects[nid] == r for nid, r in before_rects.items() if nid != moving_id)
                assert not overlaps(list(after_rects.values()))
                records['move'] = {'unchanged_other_nodes': len(before_rects) - 1, 'placement': moved['placement']}

                # Insert changes the old child's relative parent, not its world position.
                insertion_preview = await placement_env['evaluate_geometry']('previewCanvasChanges', {
                    'tasks':await tasks(project_id=pid),'operations':[{'kind':'create','task':{'id':'preview-insert','title':'Inserted task'},
                    'parentId':root_id,'existingChildId':child_ids[1]}]})
                inserted = await env['create_task_handler']('placement-test-user', '', project_id=pid,
                    title='Inserted task', parent_task_id=root_id, existing_child_id=child_ids[1])
                assert inserted.get('success'), inserted
                inserted_rects = {r['id']: r for r in await measure(await tasks(project_id=pid))}
                assert all(inserted_rects[nid] == r for nid, r in after_rects.items())
                assert not overlaps(list(inserted_rects.values()))
                records['insert'] = {'unchanged_world_positions': len(after_rects)}
                insertion_actual=await placement_env['evaluate_geometry']('getCanvasLayout',{'tasks':await tasks(project_id=pid)})
                predicted={n['id']:n['worldPosition'] for n in insertion_preview['nodes']}
                actual={n['id']:n['worldPosition'] for n in insertion_actual['nodes']}
                assert actual.pop(inserted['task_id'])==predicted.pop('preview-insert')
                assert actual==predicted


                # Failure must occur before task writes, not silently fall back.
                count_before = len(await tasks(project_id=pid))
                async def broken(*a, **kw): raise RuntimeError('measurement unavailable')
                env['plan_task_placement'] = broken
                result = await env['create_task_handler']('placement-test-user', '', project_id=pid,
                                                        title='Must not save', parent_task_id=parent['task_id'])
                assert not result['success']
                assert len(await tasks(project_id=pid)) == count_before
                env['plan_task_placement'] = placement_env['plan_task_placement']

                # Region insertion: real task API, Python preview/receipt and JS oracle.
                region_records = []
                for mode in ('order', 'created', 'periodic'):
                    rpid = 'region-insert-' + mode + '-' + uuid.uuid4().hex
                    projects.add(rpid)
                    await call('POST','/api/project',json={'id':rpid,'name':rpid,'users':['placement-test-user']})
                    rid = str(uuid.uuid4())
                    mids = [str(uuid.uuid4()) for _ in range(3)]
                    leafids = [str(uuid.uuid4()) for _ in range(3)]
                    def fixture(tid,title,**extra):
                        return {'id':tid,'project_id':rpid,'title':title,'type':'task','childrenId':[],
                                'relPos':{'x':0,'y':0},'users':['placement-test-user'],**extra}
                    edges={mid:{'type':'chore','order':(i+1)*10,'offset':{'x':0,'y':0}} for i,mid in enumerate(mids)}
                    area=fixture(rid,'Area',type='periodic_group' if mode=='periodic' else 'chore_area',childrenId=mids,childrenEdgeState=edges,
                        choreZone={'unifiedBody':True,'offset':{'x':0,'y':0},'sort':mode if mode=='created' else 'order'},
                        periodicZone={'unifiedBody':True,'offset':{'x':0,'y':0},'recentLimit':2})
                    await add(area)
                    for i,(mid,leaf) in enumerate(zip(mids,leafids)):
                        await add(fixture(mid,'Member '+str(i),childrenId=[leaf],primaryParentId=rid,
                            createddatetime=f'200{i}-01-01T00:00:00',periodicSpawn={'occurrenceDate':f'{2099-i}-01-01'}))
                        await add(fixture(leaf,'Leaf '+str(i),primaryParentId=mid,relPos={'x':0,'y':70}))
                        # add_task assigns its own creation timestamp; establish historical fixtures via API.
                        await update({'id':mid,'project_id':rpid,'createddatetime':f'200{i}-01-01T00:00:00'})
                    before_rows=await tasks(project_id=rpid)
                    before_facts=await placement_env['evaluate_geometry']('getCanvasLayout',{'tasks':before_rows})
                    operation={'kind':'create','task':fixture('preview-region','Inserted',createddatetime='2026-10-16T00:00:00'),
                               'parentId':rid,'existingChildId':mids[1]}
                    preview=await placement_env['evaluate_geometry']('previewCanvasChanges',{'tasks':before_rows,'operations':[operation]})
                    js_preview=await page.evaluate('payload=>FlowtaskPlacement.previewCanvasChanges(payload)',{'tasks':before_rows,'operations':[operation]})
                    assert preview['regionInsertions'][0]['outcome']==js_preview['regionInsertions'][0]['outcome']
                    assert {n['id']:(n['worldPosition'],n['hidden']) for n in preview['nodes']}=={n['id']:(n['worldPosition'],n['hidden']) for n in js_preview['nodes']}
                    result=await env['create_task_handler']('placement-test-user','',project_id=rpid,title='Inserted',parent_task_id=rid,existing_child_id=mids[1])
                    assert result['success'],result
                    after_rows=await tasks(project_id=rpid)
                    after_facts=await placement_env['evaluate_geometry']('getCanvasLayout',{'tasks':after_rows})
                    new_id=result['task_id']; area_after=next(t for t in after_rows if t['id']==rid)
                    assert area_after['childrenId']==[mids[0],new_id,mids[2]]
                    assert area_after['childrenEdgeState'][new_id]['order']==20
                    assert mids[1] not in area_after['childrenEdgeState']
                    old_by={t['id']:t for t in before_rows};new_by={t['id']:t for t in after_rows}
                    for tid in [mids[0],mids[2],*leafids]:
                        assert old_by[tid]==new_by[tid],(mode,tid,'persistent task changed')
                    assert all(area_after['childrenEdgeState'][mid]==edges[mid] for mid in (mids[0],mids[2]))
                    expected={n['id']:(n['worldPosition'],n['hidden']) for n in preview['nodes']}
                    actual={n['id']:(n['worldPosition'],n['hidden']) for n in after_facts['nodes']}
                    expected[new_id]=expected.pop('preview-region')
                    assert actual==expected,(mode,actual,expected)
                    # JS oracle measures cards; runtime remains the Python approximation.
                    assert not [i for i in js_preview['introducedIssues'] if i['kind']=='overlap'], js_preview['introducedIssues']
                    new_overlaps=[i for i in preview['introducedIssues'] if i['kind']=='overlap']
                    assert not new_overlaps,(mode,new_overlaps)
                    outcome=preview['regionInsertions'][0]['outcome']
                    assert outcome=={'order':'slot_taken_over','created':'sorted_elsewhere','periodic':'hidden_by_recent_limit'}[mode]
                    # Exercise the real write wrapper with before/after snapshots (no second write).
                    region_env=dict(vars(typing),json=json,hashlib=hashlib,wraps=wraps,__package__='region_receipt_test',evaluate_geometry=placement_env['evaluate_geometry'])
                    load_defs(TOOLS/'layout.py',region_env)
                    owned=types.ModuleType('region_receipt_test.tools');owned.load_owned_task=env['_load_owned_task']
                    sys.modules['region_receipt_test.tools']=owned
                    sys.modules['region_receipt_test.layout_model']=sys.modules['placement_model_api.layout_model']
                    states=iter([before_rows,after_rows])
                    async def read_region(*args):return next(states)
                    async def completed_write(*args,**kwargs):return dict(result)
                    region_env['read_project']=read_region
                    receipt=await region_env['with_layout_impact'](completed_write)('placement-test-user','',project_id=rpid,parent_task_id=rid,existing_child_id=mids[1])
                    assert receipt['layoutImpact']['geometryStatus']=='estimated',receipt
                    fact=receipt['layoutImpact']['projects'][0]['regionInsertions'][0]
                    assert fact['outcome']==outcome and fact['unchangedOtherMembersPersistence']
                    sys.modules.pop('region_receipt_test.tools',None);sys.modules.pop('region_receipt_test.layout_model',None)
                    before_nodes={n['id']:n for n in before_facts['nodes']}
                    region_records.append({'mode':mode,'outcome':outcome,'oldOrder':20,'newOrder':20,
                        'coordinates':[{'node':label,'before':before_nodes.get(tid,{}).get('worldPosition'),
                            'after':actual[tid][0],'hidden':actual[tid][1]} for label,tid in [('first',mids[0]),('inserted',new_id),('replaced',mids[1]),('replaced-leaf',leafids[1]),('last',mids[2])]],
                        'previewMatchesApi':True,'jsMatchesPython':True,'newOverlaps':len(new_overlaps)})
                    appended=await create(rpid,'Appended',rid)
                    assert appended['success']
                    appended_area=next(t for t in await tasks(project_id=rpid) if t['id']==rid)
                    assert appended_area['childrenEdgeState'][appended['task_id']]['order']==31
                records['region_insertions']=region_records

                titles_file = Path('/tmp/flowtask-placement-chain-titles.json')
                titles = json.loads(titles_file.read_text()) if titles_file.exists() else [
                    'FlowApplet 产品集成', 'customize-runner: customize the local execution runner',
                    '添加工具', 'context-window: managing conversation context windows',
                    '重启恢复', '保存继续', '停止与输入', '文档站基建']
                chain_pid = 'placement-chain-' + uuid.uuid4().hex
                projects.add(chain_pid)
                await call('POST', '/api/project', json={'id': chain_pid, 'name': chain_pid, 'users': ['placement-test-user']})
                parent_id = None
                for title in titles:
                    item = await create(chain_pid, title, parent_id)
                    parent_id = item['task_id']
                chain = await measure(await tasks(project_id=chain_pid))
                assert not overlaps(chain)
                ordered = sorted(chain, key=lambda r: r['y'])
                gaps = [b['y'] - a['y'] - a['height'] for a, b in zip(ordered, ordered[1:])]
                # Model sizes can differ from DOM; report actual gaps, never label them model measurements.
                assert all(g >= 0 for g in gaps)
                records['chain'] = {'heights': [r['height'] for r in ordered], 'gaps': gaps, 'overlaps': overlaps(chain)}

                # Real write receipt + real API delete semantics: children survive.
                receipt_env = dict(vars(typing), json=json, hashlib=hashlib, wraps=wraps,
                    __package__='placement_receipt_test', evaluate_geometry=placement_env['evaluate_geometry'])
                load_defs(TOOLS / 'layout.py', receipt_env)
                module=types.ModuleType('placement_receipt_test.tools')
                module.load_owned_task=env['_load_owned_task']
                sys.modules['placement_receipt_test.tools']=module
                async def read_project(user_id, project_id):
                    assert project_id in projects
                    return await tasks(project_id=project_id)
                receipt_env['read_project']=read_project
                async def remove(task_id):return await call('POST','/api/delete_task',json={'task_id':task_id})
                env['delete_task_in_flowtask']=remove
                try:
                    prior=await tasks(project_id=chain_pid)
                    root=next(t for t in prior if not t.get('primaryParentId'))
                    predicted=await placement_env['evaluate_geometry']('previewCanvasChanges',{'tasks':prior,'operations':[{'kind':'delete','taskId':root['id']}]})
                    result=await receipt_env['with_layout_impact'](env['delete_task_handler'])(
                        'placement-test-user','',task_id=root['id'])
                    assert result['success'] and result['layoutImpact']['geometryStatus']=='estimated',result
                    report=result['layoutImpact']['projects'][0]
                    remaining=await tasks(project_id=chain_pid)
                    assert len(remaining)==len(prior)-1
                    assert report['removedIds']==[root['id']]
                    assert len(report['removedNodes'])==1
                    actual={n['id']:(n['worldPosition'],n['hidden']) for n in report['nodes']}
                    planned={n['id']:(n['worldPosition'],n['hidden']) for n in predicted['nodes']}
                    assert actual==planned
                    assert all(t['relPos']==next(old['relPos'] for old in prior if old['id']==t['id']) for t in remaining)
                    records['delete_receipt']={'removed':len(report['removedIds']),'descendants_retained':len(remaining),'preview_matches_api':True}
                    # Cross-project preview against the actual move API, not a second mock mutator.
                    destination=parents['before'][0]
                    moving=next(t for t in remaining if t['primaryParentId']==root['id'])
                    snapshots={chain_pid:remaining,destination:await tasks(project_id=destination)}
                    cross=await placement_env['evaluate_geometry']('previewProjectCanvasChanges',{'projects':snapshots,
                        'operations':[{'kind':'move_to_project','projectId':chain_pid,'taskId':moving['id'],'targetProjectId':destination}]})
                    async def transfer(task_id,target_project_id):
                        return await call('POST','/api/move_task_to_project',json={'task_id':task_id,'target_project_id':target_project_id})
                    env['move_task_to_project_in_flowtask']=transfer
                    moved=await receipt_env['with_layout_impact'](env['move_task_to_project_handler'])(
                        'placement-test-user','',task_id=moving['id'],target_project_id=destination)
                    assert moved['success'] and moved['layoutImpact']['geometryStatus']=='estimated',moved
                    for expected in cross['projects']:
                        actual=next(p for p in moved['layoutImpact']['projects'] if p['projectId']==expected['projectId'])
                        assert {n['id']:(n['worldPosition'],n['hidden']) for n in actual['nodes']}=={n['id']:(n['worldPosition'],n['hidden']) for n in expected['nodes']}
                        assert not expected['writePlan']['deletedIds']
                    records['cross_project']={'preview_matches_api':True,'moved_nodes':len(remaining),'checked_projects':2}

                finally:
                    sys.modules.pop('placement_receipt_test.tools',None)

            finally:
                for pid in projects:
                    await call('POST', '/api/delete_project', json={'id': pid})
                    assert not await tasks(project_id=pid)
                    assert server.redis_client.get('project:' + pid) is None
                await browser.close()
            records['cleanup'] = {'projects_removed': len(projects), 'isolated_redis': True}
            Path('/tmp/flowtask-placement-api-results.json').write_text(json.dumps(records, ensure_ascii=False, indent=2))


def overlaps(rects):
    pairs = []
    for i, a in enumerate(rects):
        for b in rects[i + 1:]:
            area = max(0, min(a['x'] + a['width'], b['x'] + b['width']) - max(a['x'], b['x'])) * max(
                0, min(a['y'] + a['height'], b['y'] + b['height']) - max(a['y'], b['y']))
            if area > .01: pairs.append(area)
    return pairs

"""No browser/API required: calibrated model, JS goldens and drift-independent runtime."""
import asyncio
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import shutil

import pytest

ROOT=Path(__file__).resolve().parents[2]
SOURCE=ROOT/'backend/agent/tools/flowtask/layout_model'
spec=importlib.util.spec_from_file_location('flowtask_model_test',SOURCE/'__init__.py')
model=importlib.util.module_from_spec(spec)
spec.loader.exec_module(model)


def t(id, title=None, parent=None, x=0, y=0, **extra):
    return dict(id=id,title=title or id,type='task',childrenId=[],relPos=dict(x=x,y=y),primaryParentId=parent,**extra)


@pytest.mark.parametrize('method,payload', [
    ('getCanvasLayout', dict(tasks=[t('parent')])),
    ('planMeasuredPlacement', dict(tasks=[t('parent')], parentId='parent', task=t('new'))),
    ('previewCanvasChanges', dict(tasks=[t('parent')], operations=[dict(kind='create', task=t('new'), parentId='parent')])),
    ('previewProjectCanvasChanges', dict(projects={'source': [t('parent')], 'target': []},
        operations=[dict(kind='move_to_project', projectId='source', targetProjectId='target', taskId='parent')])),
])
def test_frontend_drift_does_not_gate_model(tmp_path, monkeypatch, method, payload):
    # Mirror the default relative source lookup, without modifying the real checkout.
    snapshot = tmp_path/'backend/agent/tools/flowtask/layout_model'
    shutil.copytree(SOURCE, snapshot)
    core=ROOT/'FlopsWeb/src/flowtask-core'
    for name in model.MANIFEST['files']:
        dest=tmp_path/'FlopsWeb/src/flowtask-core'/name
        dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(core/name,dest)
    spec=importlib.util.spec_from_file_location('drift_independent_model',snapshot/'__init__.py')
    isolated=importlib.util.module_from_spec(spec);spec.loader.exec_module(isolated)
    expected=isolated.evaluate(method, deepcopy(payload))
    (tmp_path/'FlopsWeb/src/flowtask-core/components/FlowChart/FlowChart.jsx').write_text('// changed frontend source')
    def forbidden(*args, **kwargs):
        raise AssertionError('Manual source diagnosis must never gate model operations')
    monkeypatch.setattr(isolated, 'check_sources', forbidden)
    assert isolated.evaluate(method, deepcopy(payload)) == expected


def test_js_dom_goldens():
    data=json.loads((ROOT/'backend/tests/fixtures/flowtask-layout/golden.json').read_text())
    assert data['coreCommit']==model.MANIFEST['coreCommit']
    for case in data['cases']:
        actual={n['id']:n for n in model.get_layout(case['tasks'])['nodes']}
        for ref in case['expected']:
            n=actual[ref['id']]
            assert n['hidden']==ref['hidden'],(case['name'],ref['id'])
            assert n['size']['source']=='layout-model-v1' and n['size']['measuredAt'] is None
            for dim in ('width','height'):
                assert abs(n['size'][dim]-ref['size'][dim])<=.15*ref['size'][dim],(case['name'],ref,n)
            for dim in ('x','y'):
                assert abs(n['worldPosition'][dim]-ref['position'][dim])<=20,(case['name'],ref,n)
    for p in data['placements']:
        n=model.nearby(**p['input'])
        assert n['position']==p['expected']['position']
        assert n['relPos']==p['expected']['relPos']


def test_chain_siblings_and_neighbor_regressions():
    siblings=[t('parent'),*[t(id,parent='parent',y=100) for id in ['a','b','c']],t('external',x=160,y=110)]
    siblings[0]['childrenId']=['a','b','c']
    copy=deepcopy(siblings)
    before=model.get_layout(siblings)
    after=model.preview(siblings,[dict(kind='move',taskId=id,parentId='parent') for id in ['a','b','c']])
    assert len(before['issues'])==3 and not after['issues']
    assert siblings==copy and after['unchangedExistingPositions']
    assert next(n for n in after['nodes'] if n['id']=='external')['worldPosition']==dict(x=160,y=110)
    chain=[t('parent'),t('a','customize-runner: customize the local execution runner',parent='parent',y=70),t('b',parent='a',y=70),t('c','context-window: managing conversation context windows',parent='b',y=70),t('d',parent='c',y=70)]
    for a,b in zip(chain,chain[1:]):a['childrenId']=[b['id']]
    assert len(model.get_layout(chain)['issues'])==2
    moved=model.preview(chain,[dict(kind='move',taskId=n['id'],parentId=n['primaryParentId']) for n in chain[1:]])
    assert not moved['issues']
    assert moved['geometryStatus']=='estimated'


def test_insertion_delete_and_cross_project_preserve_stored_positions():
    tasks=[t('parent'),t('child',parent='parent',y=150),t('leaf',parent='child',y=100),t('external',x=400)]
    tasks[0]['childrenId']=['child'];tasks[1]['childrenId']=['leaf']
    before=model.get_layout(tasks)
    inserted=model.preview(tasks,[dict(kind='create',task=t('new'),parentId='parent',existingChildId='child')])
    old={n['id']:n['worldPosition'] for n in before['nodes']}
    assert all(n['worldPosition']==old[n['id']] for n in inserted['nodes'] if n['id'] in old)
    deleted=model.preview(tasks,[dict(kind='delete',taskId='parent')])
    assert deleted['writePlan']['deletedIds']==['parent']
    assert {n['id'] for n in deleted['nodes']}=={'child','leaf','external'}
    assert all(t['relPos']==next(x['relPos'] for x in tasks if x['id']==t['id']) for t in deleted['candidateTasks'])
    moved=model.preview_projects({'source':tasks,'target':[]},[dict(kind='move_to_project',projectId='source',targetProjectId='target',taskId='child')])
    reports={p['projectId']:p for p in moved['projects']}
    assert reports['source']['writePlan']['deletedIds']==[]
    assert set(reports['source']['writePlan']['movedOutIds'])=={'child','leaf'}
    assert [t['relPos'] for t in reports['target']['candidateTasks']]==[tasks[1]['relPos'],tasks[2]['relPos']]


def test_default_dispatch_never_loads_renderer(monkeypatch):
    # Import just the facade under a minimal package: production imports otherwise
    # boot the entire agent. Its default path and model imports run unchanged.
    import sys,types
    package=types.ModuleType('model_dispatch_test');package.__path__=[str(SOURCE.parent)]
    monkeypatch.setitem(sys.modules,'model_dispatch_test',package)
    browser=types.ModuleType('agent.tools.browser_service.client')
    def forbidden():raise AssertionError('No browser in default geometry')
    browser.get_client=forbidden
    monkeypatch.setitem(sys.modules,'agent.tools.browser_service.client',browser)
    spec=importlib.util.spec_from_file_location('model_dispatch_test.placement',SOURCE.parent/'placement.py')
    facade=importlib.util.module_from_spec(spec);spec.loader.exec_module(facade)
    monkeypatch.setattr(facade,'load_renderer',forbidden)
    tasks=[t('parent')]
    for method,payload in [('getCanvasLayout',dict(tasks=tasks)),('planMeasuredPlacement',dict(tasks=tasks,parentId='parent',task=t('new'))),('previewCanvasChanges',dict(tasks=tasks,operations=[dict(kind='create',task=t('new'),parentId='parent')]))]:
        result=asyncio.run(facade.evaluate_geometry(method,payload))
        assert result['geometryStatus']=='estimated' and result['geometrySource']=='layout-model-v1'


def test_pagination_never_limits_collision_check_and_empty_is_honest():
    report=model.get_layout([t(str(i),x=i*300) for i in range(65)]+[t('collision',x=64*300)])
    assert len(report['nodes'])==66
    assert report['issues'][0]['nodeIds']==['64','collision']
    assert all(i['confidence']=='suspected' for i in report['issues'])
    empty=model.get_layout([])
    assert empty['geometryStatus']=='estimated' and empty['issues']==[]


def test_invalid_coordinates_fail_instead_of_fake_zero_geometry():
    for position in [dict(x=float('nan'),y=0),dict(x=0,y=None),dict(x='broken',y=20)]:
        with pytest.raises(ValueError,match='Invalid persisted relPos'):
            model.get_layout([{**t('broken'),'relPos':position}])


def test_region_filters_occurrence_fallback_and_default_viewport():
    parent={**t('region'),'type':'periodic_group','childrenId':['old','start','created'],
            'childrenEdgeState':{n:dict(type='chore',order=i) for i,n in enumerate(['old','start','created'])},'periodicZone':dict(recentLimit=2)}
    rows=[parent,t('old',periodicSpawn=dict(occurrenceDate='2026-09-22')),t('start',startdatetime='2026-10-13T00:00:00'),t('created',createddatetime='2026-10-20T00:00:00')]
    shown,hidden=model.ordered_members(parent,{t['id']:t for t in rows},0)
    assert shown==['created','start'] and hidden==['old']
    parent['type']='chore_area';parent['choreZone']=dict(filter='hide_week_done')
    rows[1].update(done=True,completed_time='2026-10-15T00:00:00')
    rows[2].update(done=True,completed_time='2026-10-01T00:00:00')
    shown,hidden=model.ordered_members(parent,{t['id']:t for t in rows},model.timestamp('2026-10-16T00:00:00'))
    assert shown==['old','created'] and hidden==['start']
    report=model.get_layout([t('u2',unorganized=True),t('u1',unorganized=True)])
    ns={n['id']:n for n in report['nodes']}
    assert ns['u1']['worldPosition']==dict(x=38,y=54)
    assert ns['u2']['worldPosition']==dict(x=38,y=116)
    assert report['viewportStatus']=='assumed-default-not-user-viewport'


def test_refresh_cannot_bless_stale_js_bundle(tmp_path, monkeypatch):
    spec=importlib.util.spec_from_file_location('golden_generator_test',ROOT/'backend/tests/generate_flowtask_layout_goldens.py')
    generator=importlib.util.module_from_spec(spec);spec.loader.exec_module(generator)
    monkeypatch.setattr(generator,'ROOT',tmp_path)
    bundle=tmp_path/'FlopsWeb/dist/task-placement';bundle.mkdir(parents=True)
    (bundle/'manifest.json').write_text(json.dumps(dict(coreCommit='old',sourceDirty=False)))
    source=tmp_path/'backend/agent/tools/flowtask/layout_model';source.mkdir(parents=True)
    (source/'sources.json').write_text(json.dumps(dict(coreCommit='old')))
    monkeypatch.setattr(generator.subprocess,'check_output',lambda args,**kwargs:'new' if 'rev-parse' in args else '')
    with pytest.raises(RuntimeError,match='current clean checkout'):
        asyncio.run(generator.main(refresh_sources=True))


@pytest.mark.parametrize('sort', ['order', 'created', 'ddl', 'periodic'])
def test_region_insertion_inherits_order_and_preserves_other_members(sort):
    members = [t(name, parent='area', createddatetime=f'200{i}-01-01', enddatetime=f'200{i}-01-01',
                 periodicSpawn={'occurrenceDate':f'{2099-i}-01-01'}) for i,name in enumerate(['a','b','c'])]
    edges = {name:dict(type='chore',order=(i+1)*10,offset=dict(x=0,y=0)) for i,name in enumerate(['a','b','c'])}
    area = {**t('area'), 'type':'periodic_group' if sort=='periodic' else 'chore_area',
            'childrenId':['a','b','c'], 'childrenEdgeState':edges,
            'choreZone':{'sort':sort,'offset':dict(x=0,y=0)}, 'periodicZone':{'recentLimit':2}}
    tasks = [area,*members]
    original = deepcopy(tasks)
    report = model.preview(tasks,[dict(kind='create',task=t('new',createddatetime='2026-10-16',enddatetime='2026-10-16'),parentId='area',existingChildId='b')])
    by_id = {n['id']:n for n in report['candidateTasks']}
    assert tasks == original
    assert by_id['area']['childrenId'] == ['a','new','c']
    assert by_id['area']['childrenEdgeState']['new'] == edges['b']
    assert 'b' not in by_id['area']['childrenEdgeState']
    assert by_id['new']['childrenId'] == ['b'] and by_id['b']['primaryParentId'] == 'new'
    for name in ['a','c']:
        assert by_id[name] == next(t for t in original if t['id']==name)
        assert by_id['area']['childrenEdgeState'][name] == edges[name]
    fact = report['regionInsertions'][0]
    assert fact['outcome'] == ('slot_taken_over' if sort=='order' else 'hidden_by_recent_limit' if sort=='periodic' else 'sorted_elsewhere')
    assert fact['unchangedOtherMembersPersistence']
    assert not [i for i in report['introducedIssues'] if i['kind']=='overlap']
    appended=model.preview(report['candidateTasks'],[dict(kind='create',task=t('appended'),parentId='area')])
    assert next(t for t in appended['candidateTasks'] if t['id']=='area')['childrenEdgeState']['appended']['order']==31

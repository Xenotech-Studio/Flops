"""Cloud dispatch and authorized view regressions; isolated storage and HTTP fixtures only."""
import asyncio
import base64
import json
import threading
from unittest.mock import AsyncMock

import httpx
import pytest

from test_codex_steering import product
from test_x_research import env, events, MESSAGE, POST, KEY
from agent.conversation_system.store import create_empty_conversation, upsert_subagent_session, get_subagent_session
from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv
from agent.tools.subagent import api as discovery


@pytest.mark.parametrize('kind', ['grok', 'flops'])
@pytest.mark.parametrize('extra', [{}, {'device_id':'offline-fixture', 'cwd':'/missing/fixture', 'executor':'offline'},
                                  {'device_id':{'invalid':True}, 'cwd':['invalid'], 'executor':42}])
def test_cloud_real_dispatch_ignores_executor_fields_for_all_operations(env, monkeypatch, kind, extra):
    p=env;p.enable()
    p.app.dependency_overrides[p.server.get_current_user_id]=p.auth
    def forbidden(*a, **k): raise AssertionError('cloud reached executor resolution')
    for name in ('_resolve_executor_id', '_list_online_local_executors', '_send_run_tool_and_wait_stream'):
        monkeypatch.setattr(p.server, name, forbidden)
    monkeypatch.setattr(discovery, '_flops_models', lambda user: {'models':[{'id':'fixture/model','display_name':'Fixture'}], 'status':'ok','source':{'kind':'fixture'}})
    async def spawn(**kwargs):
        assert not set(kwargs)&{'device_id','cwd','executor'}
        cid='test-flops-child'
        create_empty_conversation(p.r,p.user,cid,{'id':cid,'title':'Fixture Flops','user_id':p.user,
            'subagent_kind':'flops','subagent_spawner_conversation_id':p.parent})
        upsert_subagent_session(p.r,p.user,cid,{'kind':'flops','title':'Fixture Flops','status':'done','track':'none'})
        return {'success':True,'agent_type':'flops','session_id':cid,'track':'none','status':'spawned'}
    # Ordinary Flops execution is outside this test; all routing/read/queue code is real.
    monkeypatch.setattr(p.server,'_spawn_flops_subagent',spawn)
    monkeypatch.setattr(p.server,'_spawn_send_queue_drain_run',AsyncMock())
    monkeypatch.setattr(p.server,'_resolve_kagent_for_target',lambda *a,**k:(None,'not_needed'))
    async def exercise():
        if kind=='grok':p.queue.append((200,events()))
        started=await p.invoke(agent_type=kind,title='Fixture cloud',prompt='Fixture research',track='none',**extra)
        assert started['success'],started
        if kind=='grok':await p.finish(started)
        cid=started['session_id']
        if kind=='grok':p.queue.append((200,events()))
        continued=await p.invoke('subagent_continue',agent_type=kind,session_id=cid,
            prompt='Continue fixture',track='none',message_id='continue-fixture',**extra)
        assert continued['success'],continued
        if kind=='grok':await p.finish(continued)
        for operation in ('subagent_get_session','subagent_find_sessions','subagent_list_models'):
            result=await p.invoke(operation,agent_type=kind,session_id=cid,**extra)
            assert result.get('success',result.get('status')=='ok'),result
            assert all(not result.get(k) for k in ('device_id','cwd','executor'))
        for meta in (json.loads(p.r.get(f'conversation:{p.user}:{cid}')),get_subagent_session(p.r,p.user,cid)):
            assert all(not meta.get(k) for k in ('device_id','cwd','executor'))
        await asyncio.sleep(0)
    asyncio.run(exercise())
    p.app.add_api_route('/api/tools/test',p.server.test_tool,methods=['POST'])
    response=p.client.post('/api/tools/test',json={'domain_path':'/tools/subagent','tool_name':'subagent_list_models',
        'arguments':{'agent_type':kind,**extra}})
    assert response.status_code==200,response.text
    assert response.json()['status']=='ok',response.text


def test_public_schema_cloud_device_and_cwd_are_truly_optional():
    from agent.tools.tool_defs import LOCAL_EXECUTOR_TOOLS
    for tool in LOCAL_EXECUTOR_TOOLS:
        fn=tool['function'];params=fn['parameters']
        if fn['name'] not in ('subagent_start','subagent_continue','subagent_find_sessions','subagent_get_session','subagent_list_models'):
            continue
        assert {'grok','flops'}<=set(params['properties']['agent_type']['enum'])
        assert not {'device_id','cwd','executor'}&set(params.get('required',[]))
        for key in ('device_id','cwd'):
            if key in params['properties']:
                assert '填了也忽略' in params['properties'][key]['description']


@pytest.mark.parametrize('encrypted',[False,True])
def test_cloud_modal_http_live_final_encryption_acl_and_old_clients(env, monkeypatch, encrypted):
    p=env;p.enable();parent_key=b'P'*32
    p.app.dependency_overrides[p.server.get_current_user_id]=p.auth
    p.app.add_api_route('/api/conversations/{conversation_id}/subagent_view',p.server.get_subagent_conversation_view,methods=['POST'])
    if encrypted:
        meta=json.loads(p.r.get(f'conversation:{p.user}:{p.parent}'));meta['encrypted']=True
        p.r.set(f'conversation:{p.user}:{p.parent}',json.dumps(meta))
    def unwrap(transport_key,wire):
        assert wire==b'fixture-parent-wire'
        return parent_key
    monkeypatch.setattr(p.server,'decrypt_with_transport_priv',unwrap)
    gate=threading.Event()
    records=events()
    records.insert(-1,{'type':'response.output_item.done','output_index':2,'item':MESSAGE})
    records.insert(-1,gate)
    p.queue.append((200,records))
    async def exercise():
        tok=set_active_kconv(parent_key) if encrypted else None
        try: started=await p.invoke(title='Fixture live',prompt='Live fixture research',track='none')
        finally:
            if tok is not None:clear_active_kconv(tok)
        assert started['success'],started
        cid=started['session_id'];run=p.runtime.runs.find(cid);assert run
        path=f'/api/conversations/{p.parent}/subagent_view'
        body={'target':cid,'agent_type':'grok','limit_rounds':1}
        if encrypted:body['k_conv_wire']=base64.b64encode(b'fixture-parent-wire').decode()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app),base_url='http://fixture') as client:
            try:
                for _ in range(100):
                    response=await client.post(path,json=body)
                    assert response.status_code==200,response.text
                    view=response.json()
                    # Evidence and summary arrive in separate streamed frames.
                    if all(part in json.dumps(view) for part in ('Fixture evidence.', 'Fixture summary', POST)):break
                    await asyncio.sleep(.01)
                assert view['success'] and view['is_running'] and view['agent_type']=='grok'
                projected=json.dumps(view)
                assert 'Fixture evidence.' in projected and 'Fixture summary' in projected and POST in projected, view
                assert KEY not in projected and 'opaque-fixture' not in projected and 'responses_history' not in projected
                assert view['messages_full'][-1]['metadata']['live_research']
                older=await client.post(path,json={**body,'before_round_index':0})
                assert not any(m.get('metadata',{}).get('live_research') for m in older.json()['messages_full'])
                assert (await client.post(path,json={**body,'agent_type':'flops'})).status_code==400
                assert (await client.post(path,json={**body,'agent_type':'codex'})).status_code==400
                assert (await client.post(path,json=body,headers={'x-user':p.user+'-other'})).status_code==404
                missing=await client.post(path,json={**body,'target':'test-foreign-child'})
                assert missing.json()['success'] is False
                if encrypted:
                    locked=await client.post(path,json={k:v for k,v in body.items() if k!='k_conv_wire'})
                    assert locked.json()['status']=='needs_authorization'
                    assert 'Fixture evidence.' not in locked.text
                gate.set();await asyncio.wait_for(asyncio.shield(run.task),8)
                final=(await client.post(path,json=body)).json()
                assert not final['is_running'] and final['execution_status']=='done'
                assert final['research_usage']['cost_usd']==.25 and final['search_performed']
                assert len([m for m in final['messages_full'] if m['role']=='assistant'])==1
                assert not final['messages_full'][-1]['metadata'].get('live_research')
                old=(await client.post(path,json={k:v for k,v in body.items() if k!='agent_type'})).json()
                assert old['agent_type']=='grok' and old['success']
                assert 'opaque-fixture' not in json.dumps(final)
                assert 'responses_history' not in json.dumps(final)
                assert 'responses_display_ciphertext' not in json.dumps(final)
            finally:gate.set()
    asyncio.run(exercise())


def test_live_projection_rejects_missing_key_and_plaintext_downgrade():
    from agent.conversation_system.x_research_view import live_message
    chunk='data: '+json.dumps({'content':'Protected fixture'})+'\n\n'
    for key in (None,b'P'*32):
        with pytest.raises(ValueError):live_message([chunk],run_id='fixture',encrypted=True,k_conv=key)
    opaque='data: '+json.dumps({'type':'reasoning','encrypted_content':'opaque-secret'})+'\n\n'
    assert live_message([opaque],run_id='fixture',encrypted=False,k_conv=None) is None


def test_research_projection_decrypts_only_display_without_mutating_native_history():
    from agent.llm_system.responses_metadata import project_research_display, store_display
    key=b'F'*32
    meta={'reasoning_kind':'summary', 'responses_history':{'ciphertext':'opaque-native-fixture'},
          'x_research_usage':{'cost_status':'unknown'}}
    display=[{'event':'hosted_tool','id':'fixture-call','type':'x_search_call','status':'completed'},
             {'event':'citations','citations':[{'url':POST,'title':'Fixture source'}]}]
    store_display(meta,display,encrypted=True,k_conv=key)
    original=json.dumps(meta,sort_keys=True)
    projected=project_research_display(meta,k_conv=key)
    assert projected['responses_display']==display
    assert 'responses_history' not in projected and 'responses_display_ciphertext' not in projected
    assert projected['x_research_usage']=={'cost_status':'unknown'}
    assert json.dumps(meta,sort_keys=True)==original
    for wrong in (None,b'G'*32):
        with pytest.raises(ValueError):project_research_display(meta,k_conv=wrong)

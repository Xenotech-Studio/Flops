"""Isolated real Runtime + local HTTP fixtures. These tests never search X."""
import asyncio
import hashlib
import json
import threading
import uuid
from collections import deque
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from flops_agent import Runtime
from agent.llm_system import data, user_provider_keys, x_research, xai_auth, xai_responses
from agent.llm_system import responses_backend as rb, responses_metadata as rm, api, model_config, auxiliary_model
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.kernel_chatv2 import KernelChatV2Run
from agent.conversation_system.store import create_empty_conversation, get_subagent_session
from agent.conversation_system.data import completions, inbound
from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv
from subsystems.auth_system.current_user import get_current_user_id
from test_codex_steering import product

KEY = 'xai-fixture-only-not-a-real-api-key'
POST = 'https://x.com/fixture/status/1234567890'
REASON = {'type':'reasoning','id':'reason-fixture','summary':[{'type':'summary_text','text':'Fixture summary'}], 'encrypted_content':'opaque-fixture-never-real'}
MESSAGE = {'type':'message','id':'answer-fixture','role':'assistant','status':'completed',
           'content':[{'type':'output_text','text':'Fixture evidence.', 'annotations':[{'type':'url_citation','url':POST,'title':'Fixture post','start_index':0,'end_index':16}]}]}
USAGE = {'input_tokens':100, 'output_tokens':20, 'cost_in_usd_ticks':2500000000,
         'server_side_tool_usage_details':{'x_search_calls':2,'x_posts_fetched':44,'x_users_fetched':3}}


def events(kind='custom_tool_call', status='completed', usage=None):
    call = {'type':kind,'id':'search-fixture','name':'x_keyword_search','status':'completed','input':'fixture query'}
    items = [REASON, call, MESSAGE]
    return [
        {'type':'response.output_item.added','output_index':1,'item':{**call,'status':'in_progress'}},
        {'type':'response.reasoning_summary_text.delta','item_id':REASON['id'],'summary_index':0,'delta':'Fixture '},
        {'type':'response.output_item.done','output_index':0,'item':REASON},
        {'type':'response.output_item.done','output_index':1,'item':call},
        {'type':'response.output_text.delta','output_index':2,'item_id':MESSAGE['id'],'delta':'Fixture evidence.'},
        {'type':'response.'+status,'response':{'id':'resp-fixture','status':status,'output':items,
            'usage':USAGE if usage is None else usage,'incomplete_details':{'reason':'max_turns'}}},
    ]


@pytest.fixture
def env(product, monkeypatch):
    server, r, user = product
    monkeypatch.setattr(data, '_provider_key', lambda:b'K'*32)
    monkeypatch.setattr(rm, '_service_key', lambda:b'H'*32)
    monkeypatch.setattr(xai_auth, 'get_proxy_url', lambda:None)
    monkeypatch.setattr(rb, 'get_proxy_url', lambda:None)
    queue, calls = deque(), []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            calls.append(('GET',self.path,None,dict(self.headers)))
            status, value = queue.popleft()
            self.send_response(status);self.send_header('Content-Type','application/json');self.end_headers()
            self.wfile.write(json.dumps(value).encode())
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append(('POST',self.path,body,dict(self.headers)))
            status,value=queue.popleft()
            self.send_response(status);self.send_header('Content-Type','text/event-stream' if status==200 else 'application/json');self.end_headers()
            try:
                if status != 200:
                    self.wfile.write(json.dumps(value).encode());return
                for event in value:
                    if isinstance(event, threading.Event):
                        event.wait(4);continue
                    self.wfile.write(('data: '+json.dumps(event)+'\n\n').encode());self.wfile.flush()
            except (BrokenPipeError,ConnectionResetError): pass
    http=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=http.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{http.server_port}/v1'
    monkeypatch.setattr(xai_auth,'API_KEY_URL',base+'/api-key')
    monkeypatch.setitem(rb._BACKENDS,'xai',replace(xai_responses.XAI_BACKEND_CONFIG,base_url=base,use_proxy=False))
    database=FlopsDatabase(r)
    runtime=Runtime(llm=server._FlopsLLMStreamClient(),database=database,session_class=FlopsSession,
                    run_class=KernelChatV2Run,run_store=server._chatv2_store,tools=[])
    monkeypatch.setattr(server,'runtime',runtime)
    monkeypatch.setattr(server,'_kernel_database',database)
    runtime.on_session_run_marked=server._on_session_run_marked
    runtime.on_session_run_cleared=server._on_session_run_cleared
    for name in ('_inbox_sse_broadcast_line','_inbox_sse_notify_conversation_run','_inbox_sse_notify_conversation_unread','_publish_cloud_background'):
        monkeypatch.setattr(server,name,AsyncMock())
    monkeypatch.setattr(server,'_cobrowser_reap_after_run',lambda *a:None)
    monkeypatch.setattr(server,'_stash_spawner_keys_for_subagent',lambda *a,**k:True)
    parent='test-parent-'+uuid.uuid4().hex
    create_empty_conversation(r,user,parent,{'id':parent,'title':'Fixture parent','user_id':user})
    app=FastAPI();app.include_router(api.router)
    def auth(x_user: str=Header(default=user)): return x_user
    app.dependency_overrides[get_current_user_id]=auth
    client=TestClient(app)
    def enable():
        assert client.post('/api/models/provider_key',json={'provider':'xai','api_key':KEY}).status_code==200
        response=client.post('/api/models/specialist_config',json={'purpose':'x_research','enabled':True})
        assert response.status_code==200,response.text
    async def invoke(name='subagent_start',**args):
        arguments={'agent_type':'grok',**args}
        return await server._execute_via_executor_inner({'id':args.get('message_id','fixture-call')},
            function_name=name,arguments=arguments,user_id=user,conversation_id=parent,tool_domains=['/tools/subagent'])
    async def finish(result):
        assert result['success'],result
        run=runtime.runs.find(result['session_id']);assert run is not None
        await asyncio.wait_for(asyncio.shield(run.task),8)
        await asyncio.sleep(.05)
        return run
    yield SimpleNamespace(**locals())
    client.close();http.shutdown();http.server_close();thread.join(timeout=2)


def test_config_encryption_purpose_and_storage_failure(env,monkeypatch):
    p=env
    result=p.client.post('/api/models/provider_key',json={'provider':'xai','api_key':KEY,'purpose':'x_research'})
    assert result.status_code==200,result.text
    config=result.json();special=config['specialist_configs']['x_research']
    assert special['state']=='disabled' and not special['enabled']
    assert any(v['key']=='xai' and v['purposes']==['x_research'] for v in config['allowlist_provider_catalog'])
    assert all('xai/' not in model for model in config['all_models'].values())
    raw=p.r.get(f'user_provider_key_encrypted:{p.user}:xai')
    assert KEY not in raw and 'ciphertext' in raw
    assert user_provider_keys.get_user_provider_key(p.user,'xai')==KEY
    p.r.set(f'user_provider_key_encrypted:{p.user}-other:xai',raw)
    assert user_provider_keys.get_user_provider_key(p.user+'-other','xai') is None
    p.enable()
    model=special['model']
    assert p.client.post('/api/models/select',json={'model':model}).status_code==403
    with pytest.raises(HTTPException): auxiliary_model.get_litellm_model_and_kwargs(model)
    with pytest.raises(HTTPException): model_config.get_conversation_model(p.user,{'model':model})
    assert p.client.get('/api/models/config',headers={'x-user':'test-other-owner'}).json()['specialist_configs']['x_research']['enabled'] is False
    assert p.client.post('/api/models/provider_key',json={'provider':'xai','api_key':''}).json()['specialist_configs']['x_research']['state']=='needs_key'
    def fail(*a): raise OSError('private fixture error')
    monkeypatch.setattr(data,'_write',fail)
    response=p.client.post('/api/models/provider_key',json={'provider':'xai','api_key':KEY})
    assert response.status_code==503 and KEY not in response.text and 'private fixture' not in response.text
    assert not p.calls


@pytest.mark.parametrize('reply,ok,access',[
    ({'acls':['api-key:model:grok-4.7','api-key:endpoint:*']},True,'allowed'),
    ({'acls':['api-key:model:*','api-key:endpoint:*'],'api_key_disabled':True},False,'unknown'),
    ({'acls':['api-key:model:*','api-key:endpoint:*'],'team_blocked':True},False,'unknown'),
    ({'acls':['api-key:model:different','api-key:endpoint:*']},False,'denied'),
])
def test_auth_only_real_http(env,reply,ok,access):
    p=env;p.queue.append((200,{**reply,'user_id':'private-fixture-user','team_id':'private-fixture-team'}))
    response=p.client.post('/api/models/provider_key/test',json={'provider':'xai','api_key':KEY})
    assert response.status_code==200,response.text
    assert response.json()['ok'] is ok and response.json()['model_access']==access
    assert response.json()['inference_tested'] is False
    assert 'private-fixture' not in response.text and KEY not in response.text
    assert [c[:2] for c in p.calls]==[('GET','/v1/api-key')]
    assert not p.r.get(f'user_provider_key_encrypted:{p.user}:xai')


@pytest.mark.parametrize('kind',['custom_tool_call','x_search_call'])
@pytest.mark.parametrize('encrypted',[False,True])
def test_runtime_history_citations_usage_notify_and_continue(env,kind,encrypted):
    p=env;p.enable();parent_key=b'P'*32
    if encrypted:
        meta=json.loads(p.r.get(f'conversation:{p.user}:{p.parent}'));meta['encrypted']=True
        p.r.set(f'conversation:{p.user}:{p.parent}',json.dumps(meta))
    async def exercise():
        token=set_active_kconv(parent_key) if encrypted else None
        try:
            p.queue.append((200,events(kind)))
            start_args={'title':'Private fixture title','prompt':'Private fixture research','track':'notify','message_id':'first',
                        'search_options':{'allowed_x_handles':['fixture'],'from_date':'2026-11-01','to_date':'2026-11-02'}}
            result=await p.invoke(**start_args);run=await p.finish(result)
            assert run.status.value=='done',run.error
            cid=result['session_id'];meta=json.loads(p.r.get(f'conversation:{p.user}:{cid}'))
            assert meta['subagent_kind']=='grok' and meta['x_research_search_performed'] is True
            assert meta['x_research_last_usage']['cost_usd']==.25
            assert meta['x_research_last_usage']['x_posts_fetched']==44
            pending=inbound.pending(p.user,p.parent)
            assert len(pending)==1
            notification=pending[0]['_completion_ref']
            assert notification==completions.get(p.user,cid,run.id)
            assert notification['agent_type']=='grok' and notification['status']=='completed'
            assert notification['messages'] and notification['run_id']==run.id
            assert not {'summary','title','content'} & notification.keys()
            assert 'Private fixture' not in json.dumps(pending) and POST not in json.dumps(pending)
            p.server._wake_spawner_for_subagent.assert_awaited()
            duplicate=await p.invoke(**start_args);assert duplicate['deduped'] and duplicate['session_id']==cid
            assert len(p.calls)==1
            p.queue.append((200,events(kind)))
            continued=await p.invoke('subagent_continue',session_id=cid,prompt='Find contrary evidence',track='none',message_id='second')
            await p.finish(continued)
            second=p.calls[1][2]
            assert second['store'] is False and 'previous_response_id' not in second
            assert REASON in second['input'] and any(v.get('type')==kind for v in second['input'])
            assert second['tools'][0]['allowed_x_handles']==['fixture']
            assert 'max_turns' not in second and 'max_output_tokens' not in second
            assert inbound.pending(p.user,p.parent)==pending
            found=await p.invoke('subagent_find_sessions');assert found['sessions'][0]['session_id']==cid
            view=await p.invoke('subagent_get_session',session_id=cid)
            assert view['success'],view
            assert view['research_usage']['cost_usd']==.25
            assert view['research_sources'][0]['url']==POST
            direct_view=p.server._read_conversation_with_kconv(p.user,cid,p.server._get_encrypted_child_kconv(p.user,cid,meta) if encrypted else None,include_full_messages=True)
            assert direct_view['messages_full'][-1]['metadata']['responses_display']
            assert 'opaque-fixture-never-real' not in json.dumps(direct_view)
            persisted=''.join(str(p.r.get(key)) for key in p.r.scan_iter(f'conversation:{p.user}:{cid}*') if p.r.type(key)=='string')
            persisted+=''.join(p.server._chatv2_store.buffer_range(run.id,0))
            assert 'opaque-fixture-never-real' not in persisted
            if encrypted:
                assert 'Private fixture research' not in persisted and POST not in persisted
        finally:
            if token is not None: clear_active_kconv(token)
    asyncio.run(exercise())


def test_unconfigured_missing_key_and_direct_seam_bypass(env):
    p=env
    async def exercise():
        result=await p.invoke(title='fixture',prompt='fixture',track='notify')
        assert not result['success'] and '设置' in result['error']
        p.enable()
        p.r.set(f'conversation:{p.user}:{p.parent}',json.dumps({'encrypted':True,'title':'encrypted'}))
        result=await p.invoke(title='fixture',prompt='fixture',track='notify')
        assert not result['success'] and '解锁' in result['error']
        with pytest.raises(Exception):
            await p.runtime.llm.acompletion(model=p.user+':xai/grok-4.7',messages=[],flops_backend='xai',api_key=KEY)
        assert not p.calls
    asyncio.run(exercise())


@pytest.mark.parametrize('status,body', [(401, {'error': {'code': 'invalid_api_key', 'message': KEY}}),
                                       (429, {'error': {'code': 'rate_limit_exceeded', 'message': KEY}}),
                                       (500, {'error': {'message': KEY}})])
def test_paid_errors_are_not_retried_or_exposed(env,status,body,caplog):
    p=env;p.enable();p.queue.append((status,body))
    async def exercise():
        result=await p.invoke(title='Fixture',prompt='Fixture',track='notify',message_id='error')
        run=await p.finish(result)
        assert run.status.value=='failed'
        assert len(p.calls)==1
        wire=''.join(p.server._chatv2_store.buffer_range(run.id,0))
        assert KEY not in wire and KEY not in caplog.text
        meta=json.loads(p.r.get(f'conversation:{p.user}:{result["session_id"]}'))
        assert meta['x_research_last_usage']['cost_status']=='unknown'
        assert meta['x_research_last_usage']['cost_usd'] is None
        pending=inbound.pending(p.user,p.parent)
        assert len(pending)==1
        notice=pending[0]['_completion_ref']
        assert notice==completions.get(p.user,result['session_id'],run.id)
        assert notice['agent_type']=='grok' and notice['status']=='failed'
        assert KEY not in json.dumps(pending)
    asyncio.run(exercise())


def test_incomplete_history_and_no_search_claim(env):
    p=env;p.enable();p.queue.append((200,events(status='incomplete')))
    async def exercise():
        result=await p.invoke(title='Fixture',prompt='Fixture',track='none',message_id='incomplete')
        await p.finish(result)
        meta=json.loads(p.r.get(f'conversation:{p.user}:{result["session_id"]}'))
        assert meta['x_research_execution_status']=='incomplete'
        p.queue.append((200,[{'type':'response.completed','response':{'status':'completed','output':[REASON,MESSAGE], 'usage':{'input_tokens':10,'output_tokens':2}}}]))
        result=await p.invoke('subagent_continue',session_id=result['session_id'],prompt='Continue carefully',track='none',message_id='next')
        run=await p.finish(result)
        assert REASON in p.calls[1][2]['input']
        session=await p.runtime.load_session(result['session_id'],owner_id=p.user,create_if_missing=False)
        reply=session.messages[-1]
        assert reply['metadata']['search_performed'] is False
        assert '未执行可确认的 X 检索' in reply['content']
        assert reply['metadata']['x_research_usage']['cost_usd'] is None
        assert run.status.value=='done'
    asyncio.run(exercise())


def test_concurrent_writer_cancel_and_idempotency(env):
    p=env;p.enable();gate=threading.Event()
    p.queue.append((200,[events()[0],gate]))
    async def exercise():
        args=dict(title='Fixture',prompt='Fixture',track='notify',message_id='same')
        first,second=await asyncio.gather(p.invoke(**args),p.invoke(**args))
        assert first['success'],first
        assert second.get('deduped') or second['delivery']['status']=='unknown',second
        cid=first['session_id']
        for _ in range(100):
            if p.calls: break
            await asyncio.sleep(.01)
        busy=await p.invoke('subagent_continue',session_id=cid,prompt='Other input',track='none',message_id='other')
        assert busy['error_code']=='subagent_session_busy'
        conflict=await p.invoke(**{**args,'prompt':'Changed'})
        assert not conflict['success']
        run=p.runtime.runs.find(cid)
        stopped=await p.invoke('subagent_stop',session_id=cid)
        assert stopped['success'] and stopped['cost_status']=='unknown'
        assert stopped['upstream_cancel_status']=='unconfirmed'
        gate.set()
        assert run.done
        meta=json.loads(p.r.get(f'conversation:{p.user}:{cid}'))
        assert meta['x_research_execution_status']=='stopped'
        assert not meta.get('active_chat_v2_run_id')
        assert meta['x_research_last_usage']['cost_usd'] is None
        assert not get_subagent_session(p.r,p.user,cid).get('x_research_claim')
        assert len(p.calls)==1
        duplicate=await p.invoke(**args)
        assert duplicate['deduped'] and len(p.calls)==1
    try: asyncio.run(exercise())
    finally: gate.set()


def test_disabled_acl_cross_user_and_preflight_retries(env,monkeypatch):
    p=env;p.enable()
    async def exercise():
        invalid=await p.invoke(title='Fixture',prompt='Fixture',track='none',message_id='fixed',search_options={'allowed_x_handles':['@bad']})
        assert not invalid['success'] and not p.calls
        p.queue.append((200,events()))
        result=await p.invoke(title='Fixture',prompt='Fixture',track='none',message_id='fixed')
        await p.finish(result)
        cid=result['session_id']
        stranger=p.user+'-stranger';other_parent='fixture-other-'+uuid.uuid4().hex
        create_empty_conversation(p.r,stranger,other_parent,{'id':other_parent,'user_id':stranger})
        for name in ('subagent_get_session','subagent_continue','subagent_stop'):
            blocked=await p.server._execute_via_executor_inner({'id':'other'},function_name=name,
                arguments={'agent_type':'grok','session_id':cid,'prompt':'not allowed','track':'none'},
                user_id=stranger,conversation_id=other_parent,tool_domains=['/tools/subagent'])
            assert not blocked['success'],blocked
        with pytest.raises(HTTPException) as exc:
            await p.server.enqueue_send_message(cid,{'message':'ordinary bypass'},p.user,None)
        assert exc.value.status_code==403
        with pytest.raises(HTTPException):
            model_config.set_conversation_model(p.user,cid,p.client.get('/api/models/config').json()['selected_model'])
        assert p.client.post('/api/models/specialist_config',json={'purpose':'x_research','enabled':False}).status_code==200
        blocked=await p.invoke('subagent_continue',session_id=cid,prompt='Should not send',track='none')
        assert not blocked['success'] and len(p.calls)==1
    asyncio.run(exercise())


def test_native_tamper_and_local_tools_fail_closed(env):
    p=env;p.enable()
    async def exercise():
        p.queue.append((200,events()))
        result=await p.invoke(title='Fixture',prompt='Fixture',track='none',message_id='native')
        await p.finish(result)
        session=await p.runtime.load_session(result['session_id'],owner_id=p.user,create_if_missing=False)
        message=session.messages[-1]
        assert rm.unpack_history(message,user_id=p.user+'-other',model=x_research.get_config(p.user)['model'],k_conv=None) is None
        envelope=message['metadata']['responses_history']
        with pytest.raises(ValueError):
            rm.unpack_history({**message,'metadata':{'responses_history':{**envelope,'key_scope':'conversation'}}},user_id=p.user,model=envelope['model'],k_conv=None)
        p.queue.append((200,[{'type':'response.output_item.added','item':{'type':'function_call','name':'local_shell','id':'evil','arguments':'do not execute'}}]))
        result=await p.invoke('subagent_continue',session_id=result['session_id'],prompt='Check tools',track='none',message_id='tool')
        run=await p.finish(result)
        assert run.status.value=='failed'
        assert 'tool_call' not in ''.join(p.server._chatv2_store.buffer_range(run.id,0))
        assert len(p.calls)==2
    asyncio.run(exercise())


def test_public_schema_natural_completion_and_search_scope():
    from agent.tools.tool_defs import LOCAL_EXECUTOR_TOOLS
    names={t['function']['name']:t['function'] for t in LOCAL_EXECUTOR_TOOLS}
    for name in ('subagent_start','subagent_continue','subagent_list_models','subagent_find_sessions','subagent_get_session'):
        enum=names[name]['parameters']['properties']['agent_type']['enum']
        assert 'grok' in enum and 'flops' in enum and 'codex' in enum
    assert names['subagent_stop']['parameters']['required']==['agent_type','session_id']
    for name in ('subagent_start','subagent_continue'):
        props=names[name]['parameters']['properties']
        assert 'research_limits' not in props
        assert 'Grok 不使用此参数' in props['timeout_seconds']['description']
        assert '自然停止' in names[name]['description']
        assert '默认最多 3 轮' not in names[name]['description']
    with pytest.raises(HTTPException): x_research.search_options({'allowed_x_handles':['ok'],'excluded_x_handles':['bad']})
    assert x_research.search_options(None)['enable_video_understanding'] is False


@pytest.mark.parametrize('failure',['empty_eof','partial_eof','connect_timeout','read_error'])
def test_connection_or_terminal_failure_keeps_billing_unknown_and_never_resends(env,monkeypatch,failure):
    p=env;p.enable();attempts=[]
    if failure.endswith('eof'):
        p.queue.append((200,[] if failure=='empty_eof' else [events()[0]]))
    else:
        real_client=httpx.AsyncClient
        def fail(request):
            attempts.append(request)
            error=httpx.ConnectTimeout if failure=='connect_timeout' else httpx.ReadError
            raise error('fixture connection failure',request=request)
        monkeypatch.setattr(rb.httpx,'AsyncClient',lambda **kw:real_client(**kw,transport=httpx.MockTransport(fail)))
    async def exercise():
        result=await p.invoke(title='Fixture',prompt='Fixture',track='notify',message_id='connection-failure')
        run=await p.finish(result)
        assert run.status.value=='failed'
        meta=json.loads(p.r.get(f'conversation:{p.user}:{result["session_id"]}'))
        assert meta['x_research_execution_status']=='failed'
        assert meta['x_research_last_usage']['cost_usd'] is None
        assert len(p.calls)+len(attempts)==1
        pending=inbound.pending(p.user,p.parent)
        assert len(pending)==1
        notice=pending[0]['_completion_ref']
        assert notice==completions.get(p.user,result['session_id'],run.id)
        assert notice['agent_type']=='grok' and notice['status']=='failed'
        assert not get_subagent_session(p.r,p.user,result['session_id']).get('x_research_claim')
    asyncio.run(exercise())


def test_process_recovery_never_replays_paid_research(env,monkeypatch):
    from agent.conversation_system import x_research_service as service
    p=env;cid='fixture-interrupted-'+uuid.uuid4().hex;rid='fixture-run-'+uuid.uuid4().hex
    create_empty_conversation(p.r,p.user,cid,{'id':cid,'user_id':p.user,'subagent_kind':'grok','purpose':'x_research',
        'active_chat_v2_run_id':rid,'subagent_spawner_conversation_id':p.parent,'subagent_track':'none'})
    assert service._claim(p.r,p.user,cid,rid,'request','fingerprint','fingerprint') is None
    chat=AsyncMock();monkeypatch.setattr(p.server,'chat_stream',chat)
    asyncio.run(p.server._chatv2_self_call_resume(SimpleNamespace(run_id=rid,user_id=p.user,conversation_id=cid)))
    chat.assert_not_awaited();assert not p.calls
    meta=json.loads(p.r.get(f'conversation:{p.user}:{cid}'))
    assert meta['x_research_execution_status']=='interrupted' and not meta.get('active_chat_v2_run_id')
    assert meta['x_research_last_usage']['cost_status']=='unknown'
    with pytest.raises(HTTPException) as exc:
        service._claim(p.r,p.user,cid,'next-run','request','fingerprint','fingerprint')
    assert 'unknown' in str(exc.value.detail)


def test_immediate_stop_releases_writer_even_before_http(env):
    p=env;p.enable();gate=threading.Event();p.queue.append((200,[events()[0],gate]))
    async def exercise():
        result=await p.invoke(title='Fixture',prompt='Fixture',track='none',message_id='immediate')
        assert result['success'];cid=result['session_id']
        stopped=await p.invoke('subagent_stop',session_id=cid)
        assert stopped['success']
        meta=json.loads(p.r.get(f'conversation:{p.user}:{cid}'))
        assert not meta.get('active_chat_v2_run_id')
        assert not get_subagent_session(p.r,p.user,cid).get('x_research_claim')
        assert meta['x_research_last_usage']['cost_status']=='unknown'
    try: asyncio.run(exercise())
    finally: gate.set()


@pytest.mark.parametrize('legacy',[{'max_turns':3,'max_output_tokens':3000,'timeout_seconds':120},
    {'max_turns':0,'max_output_tokens':0,'timeout_seconds':0},
    {'max_turns':None,'max_output_tokens':None,'timeout_seconds':None},None,0,{}])
def test_legacy_config_limits_are_ignored_without_changing_key_or_enable(env,legacy):
    p=env;p.enable()
    credential=p.r.get(f'user_provider_key_encrypted:{p.user}:xai')
    data.write_specialist_config(p.user,'x_research',{'enabled':True,'limits':legacy})
    for response in [p.client.get('/api/models/config'),p.client.post('/api/models/specialist_config',
        json={'purpose':'x_research','enabled':True,'limits':legacy})]:
        assert response.status_code==200,response.text
        config=response.json()['specialist_configs']['x_research']
        assert config['enabled'] and config['configured'] and config['limits_enforced'] is False
        assert config['limits']=={'max_turns':None,'max_output_tokens':None,'timeout_seconds':None}
    assert p.r.get(f'user_provider_key_encrypted:{p.user}:xai')==credential
    assert data.read_specialist_config(p.user,'x_research')['limits']==legacy
    assert not p.calls


def test_long_research_natural_terminal_with_virtual_clock_and_old_limits(env,monkeypatch):
    """Real Runtime/seam/HTTP codec, simulated >120s with no elapsed-time sleep."""
    p=env;p.enable()
    data.write_specialist_config(p.user,'x_research',{'enabled':True,
        'limits':{'max_turns':3,'max_output_tokens':3000,'timeout_seconds':120}})
    real_client=httpx.AsyncClient
    requests=[];clock={'elapsed':0.0};stream_closed=[]
    text='evidence '*6000
    calls=[{'type':'custom_tool_call','id':f'search-{i}','name':'x_keyword_search',
        'status':'completed','input':f'fixture angle {i}'} for i in range(6)]
    answer={**MESSAGE,'content':[{**MESSAGE['content'][0],'text':text}]}
    output=[REASON,*calls,answer]
    usage={**USAGE,'output_tokens':6001,'server_side_tool_usage_details':{'x_search_calls':6,'x_posts_fetched':88}}
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            records=[{'type':'response.output_item.done','output_index':i,'item':item} for i,item in enumerate(output)]
            records.append({'type':'response.completed','response':{'status':'completed','output':output,'usage':usage}})
            for record in records:
                clock['elapsed']+=121
                # Let scheduled tasks run against the advanced monotonic clock.
                # An old wait_for(120) would now cancel the research.
                await asyncio.sleep(0)
                yield ('data: '+json.dumps(record)+'\n\n').encode()
        async def aclose(self): stream_closed.append(True)
    def handle(request):
        requests.append(request)
        return httpx.Response(200,headers={'content-type':'text/event-stream'},stream=Stream())
    monkeypatch.setattr(rb.httpx,'AsyncClient',lambda **kw:real_client(**kw,transport=httpx.MockTransport(handle)))
    async def exercise():
        loop=asyncio.get_running_loop();real_time=loop.time
        monkeypatch.setattr(loop,'time',lambda:real_time()+clock['elapsed'])
        args={'title':'Long fixture','prompt':'Research all fixture angles','track':'none','message_id':'long',
            'research_limits':{'max_turns':1,'max_output_tokens':256},'timeout_seconds':15,'stream_idle_timeout_seconds':1,
            'search_options':{'allowed_x_handles':['fixture'],'enable_image_understanding':True}}
        result=await p.invoke(**args)
        assert result['success'],result
        run=p.runtime.runs.find(result['session_id']);assert run is not None
        await run.task
        assert run.status.value=='done',run.error
        assert clock['elapsed']>600 and len(requests)==1 and stream_closed
        request=requests[0];body=json.loads(request.content)
        assert not set(body)&{'max_turns','max_output_tokens','max_tokens','max_completion_tokens','max_tool_calls',
            'timeout','timeout_seconds','stream_idle_timeout_seconds','deadline','research_limits'}
        assert request.extensions['timeout']=={'connect':20.0,'read':None,'write':60.0,'pool':20.0}
        assert body['tools'][0]['allowed_x_handles']==['fixture']
        assert body['tools'][0]['enable_image_understanding'] is True
        meta=json.loads(p.r.get(f'conversation:{p.user}:{result["session_id"]}'))
        assert meta['x_research_execution_status']=='done'
        assert meta['x_research_last_usage']['x_search_calls']==6
        assert meta['x_research_last_usage']['output_tokens']==6001
        assert meta['x_research_last_usage']['cost_usd']==.25
        session=await p.runtime.load_session(result['session_id'],owner_id=p.user,create_if_missing=False)
        reply=session.messages[-1];assert reply['content']==text
        view=p.server._read_conversation_with_kconv(p.user,result['session_id'],None,include_full_messages=True)
        assert view['messages_full'][-1]['content']==text  # The reading modal must not truncate long research.
        assert len(rm.unpack_history(reply,user_id=p.user,model=x_research.get_config(p.user)['model'],k_conv=None).items)==8
        for legacy in [None,0,{'max_turns':0,'max_output_tokens':None}]:
            duplicate=await p.invoke(**{**args,'research_limits':legacy,'timeout_seconds':legacy})
            assert duplicate['deduped'],duplicate
        assert len(requests)==1
    asyncio.run(exercise())
    assert rb.ResponsesBackendConfig(name='fixture',base_url='https://fixture.invalid').read_timeout==600.0


def test_legacy_writer_deadline_cannot_unlock_active_or_unknown_research(env):
    from agent.conversation_system import x_research_service as service
    p=env;cid='test-legacy-claim-'+uuid.uuid4().hex
    p.r.set(f'subagent_session:{p.user}:{cid}',json.dumps({'x_research_claim':{'run_id':'old','until':0}}))
    with pytest.raises(HTTPException,match='busy'):
        service._claim(p.r,p.user,cid,'next','different','fingerprint','fingerprint')
    p.r.delete(f'subagent_session:{p.user}:{cid}')
    create_empty_conversation(p.r,p.user,cid,{'id':cid,'user_id':p.user,'x_research_execution_status':'running'})
    with pytest.raises(HTTPException,match='busy'):
        service._claim(p.r,p.user,cid,'next','different','fingerprint','fingerprint')
    assert not p.calls


def test_legacy_idempotency_fingerprint_still_dedupes_without_paid_replay(env):
    p=env;p.enable()
    args={'agent_type':'grok','title':'Old fixture','prompt':'Old fixture','track':'none',
          'message_id':'old-delivery','research_limits':{'max_turns':3},'timeout_seconds':120}
    cid=uuid.uuid5(uuid.NAMESPACE_URL,json.dumps(['flops-x-research',p.user,p.parent,args['message_id']])).hex
    fingerprint=hashlib.sha256(json.dumps({k:v for k,v in args.items() if k!='message_id'},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    p.r.set(f'subagent_session:{p.user}:{cid}',json.dumps({'x_research_deliveries':{
        'old-delivery':{'fingerprint':fingerprint,'state':'accepted','run_id':'old-run'}}}))
    result=asyncio.run(p.invoke(**args))
    assert result['deduped'] and result['run_id']=='old-run'
    assert not p.calls

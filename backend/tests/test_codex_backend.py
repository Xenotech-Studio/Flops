"""Codex channel through real HTTP, converter and the shared client; isolated storage."""
import asyncio
import copy
import json
import threading
import time
from collections import deque
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import redis

from agent.llm_system import codex_catalog as catalog, codex_oauth as oauth, codex_tokens as store
from agent.llm_system import codex_stream, responses_backend as rb, responses_metadata as rm, model_config as mc
from agent.llm_system import auxiliary_model as aux, thinking_config as thinking
from agent.llm_system.stream_chunks import ResponsesStateFinishChunk
from flops_agent import FinishStreamChunk, ProviderStreamChunk, ReasoningStreamChunk, TextStreamChunk, ToolCallStreamChunk
from flops_agent.engine.stream import StreamAccumulator
from test_codex_oauth import token_reply


def event(kind, **fields): return {'type': kind, **fields}
def done(items=(), **usage): return event('response.completed', response={'status':'completed','output':list(items), 'usage':usage or {'input_tokens':1200,'output_tokens':12,'total_tokens':1212,'input_tokens_details':{'cached_tokens':1024}}})
def item_done(item, index=0): return event('response.output_item.done',output_index=index,item=item)
REASON={'type':'reasoning','id':'rs','summary':[{'type':'summary_text','text':'Short summary'}], 'encrypted_content':'opaque-fixture-only'}
CALL={'type':'function_call','id':'fc','call_id':'call_fixture','name':'fixture_add','arguments':'{"a":1,"b":2}'}
MSG={'type':'message','id':'msg','role':'assistant','phase':'final_answer','status':'completed','content':[{'type':'output_text','text':'OK','annotations':[{'type':'url_citation','url':'https://example.org/source','title':'Source','start_index':0,'end_index':2}]}]}
MODELS={'models':[{'slug':'fixture-codex','display_name':'Fixture Codex','visibility':'list','context_window':272000,'max_context_window':1000000,'supported_reasoning_levels':[{'effort':'low'},{'effort':'high'}],'default_reasoning_level':'low','supports_reasoning_summary_parameter':True,'input_modalities':['text','image']}]}

@pytest.fixture
def upstream(monkeypatch):
    r=redis.Redis(db=7);r.flushdb();monkeypatch.setattr(store,'_redis',lambda:r)
    monkeypatch.setattr(store,'_master_key',lambda:b'C'*32);monkeypatch.setattr(rm,'_service_key',lambda:b'H'*32)
    monkeypatch.setattr(catalog,'get_proxy_url',lambda:None);monkeypatch.setattr(rb,'get_proxy_url',lambda:None)
    queue=deque();calls=[];wire_bodies=[];closed=threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_): pass
        def do_GET(self):
            calls.append(('GET',self.path,None,dict(self.headers)))
            status,data=queue.popleft();self.send_response(status);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(json.dumps(data).encode())
        def do_POST(self):
            raw = self.rfile.read(int(self.headers['Content-Length']))
            body = json.loads(raw)
            wire_bodies.append((body, raw))
            calls.append(('POST',self.path,body,dict(self.headers)))
            status,data=queue.popleft();self.send_response(status)
            self.send_header('Content-Type','text/event-stream' if status==200 else 'application/json');self.end_headers()
            try:
                if status!=200:self.wfile.write(json.dumps(data).encode());return
                for v in data:
                    self.wfile.write(('data: '+json.dumps(v)+'\n\n').encode());self.wfile.flush()
            except (BrokenPipeError,ConnectionResetError):pass
            finally: closed.set()
    http=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=http.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{http.server_port}'
    monkeypatch.setattr(catalog,'API_BASE',base)
    config=replace(codex_stream.CODEX_BACKEND_CONFIG,base_url=base,use_proxy=False)
    monkeypatch.setitem(rb._BACKENDS,'codex',config)
    uid='test-codex-owner';model=uid+':codex/fixture-codex'
    cred=oauth._credential(token_reply())
    assert store.compare_write(uid,{'credentials':None},{'credentials':(cred,None)})
    def directory(data=MODELS):queue.append((200,data));return catalog.refresh_models(uid)
    async def call(messages=None, **kw):
        import server
        stream=await server._llm_stream_client.acompletion(model='openai/fixture-codex',api_key=cred['access_token'],flops_backend='codex',messages=messages or [{'role':'user','content':'fixture'}],**kw)
        try:return [c async for c in stream]
        finally:await stream.aclose()
    yield SimpleNamespace(**locals())
    http.shutdown();http.server_close();thread.join(timeout=2)


def test_directory_owner_window_effort_routes_and_failure_keeps_success(upstream):
    p=upstream;result=p.directory()
    assert result['models'][0]['context_window']==272000
    info=catalog.model_window_info(p.model);assert info=={'tokens':272000,'source':'provider','is_fallback':False,'queried_at':result['queried_at']}
    assert mc.model_context_window_info(p.model)==info
    assert catalog.model_window_info('test-other:codex/fixture-codex')['source']=='default'
    assert catalog.model_window_info('codex/fixture-codex')['source']=='default'
    assert not catalog.cached_models('test-other')
    assert thinking.supported_strengths_for_model(p.model)==['low','high']
    kwargs=thinking.thinking_kwargs_smart(p.model,user_strength='high');assert kwargs['reasoning_effort']=='high' and kwargs['reasoning_summary']=='auto'
    model,kw=aux.get_litellm_model_and_kwargs(p.model);assert model=='openai/fixture-codex' and kw['flops_backend']=='codex'
    p.queue.append((429,{'error':'fixture'}))
    with pytest.raises(store.CodexError):catalog.refresh_models(p.uid)
    assert catalog.model_window_info(p.model)==info
    assert all(c[0]=='GET' for c in p.calls)
    assert p.calls[0][3]['User-Agent'].startswith('Flops/')
    public=json.dumps(mc.get_model_config_payload(p.uid))
    assert p.model in public and 'access_token' not in public and 'fixture-refresh' not in public
    assert p.model not in json.dumps(mc.get_model_config_payload('test-other'))


def test_shared_client_real_transport_native_history_summary_tool_usage(upstream):
    p=upstream;p.directory()
    p.queue.append((200,[event('response.output_item.added',output_index=0,item={**REASON,'summary':[]}),
        event('response.reasoning_summary_text.delta',item_id='rs',summary_index=0,delta='Short '),
        item_done(REASON),event('response.output_item.added',output_index=1,item={**CALL,'arguments':''}),
        event('response.function_call_arguments.delta',item_id='fc',delta='{"a":1,'),
        event('response.function_call_arguments.done',item_id='fc',arguments=CALL['arguments']),item_done(CALL,1),done()]))
    chunks=asyncio.run(p.call(reasoning_effort='high',reasoning_summary='auto',max_output_tokens=42))
    assert ''.join(c.text for c in chunks if isinstance(c,ReasoningStreamChunk))=='Short summary'
    args=''.join(c.arguments_delta or '' for c in chunks if isinstance(c,ToolCallStreamChunk));assert args==CALL['arguments']
    finish=next(c for c in chunks if isinstance(c,ResponsesStateFinishChunk));assert finish.reason=='tool_calls'
    assert list(finish.output_items)==[REASON,CALL]
    assert 'opaque-fixture' not in repr(finish)
    usage=next(c.usage for c in chunks if isinstance(c,FinishStreamChunk) and c.usage)
    assert usage['prompt_tokens']==1200 and usage['prompt_tokens_details']['cached_tokens']==1024
    body=p.calls[-1][2];assert body['store'] is False and body['stream'] is True
    assert body['reasoning']=={'effort':'high','summary':'auto'}
    assert 'reasoning.encrypted_content' in body['include'] and 'max_output_tokens' not in body
    message={'role':'assistant','content':None,'tool_calls':[{'id':'call_fixture','type':'function','function':{'name':'fixture_add','arguments':CALL['arguments']}}]}
    message['metadata']={'responses_history':rm.pack_history(message,list(finish.output_items),user_id=p.uid,model=p.model,encrypted=False,k_conv=None)}
    restored=rm.unpack_history(message,user_id=p.uid,model=p.model,k_conv=None)
    p.queue.append((200,[item_done(MSG),done()]))
    second=asyncio.run(p.call([{'role':'user','content':'fixture'}, {**message,'_responses_history':restored}, {'role':'tool','tool_call_id':'call_fixture','content':'3'}]))
    body=p.calls[-1][2];kinds=[m.get('type') for m in body['input']]
    assert kinds==['message','reasoning','function_call','function_call_output']
    assert body['input'][1]['encrypted_content']=='opaque-fixture-only'
    assert body['input'][2]['call_id']==body['input'][3]['call_id']
    assert ''.join(c.text for c in second if isinstance(c,TextStreamChunk))=='OK'
    assert any(isinstance(c,ProviderStreamChunk) and c.event=='citations' for c in second)


def test_hosted_events_do_not_execute_locally_and_text_not_duplicated(upstream):
    p=upstream
    hosted={'type':'web_search_call','id':'ws','status':'completed','action':{'query':'fixture','sources':[{'url':'https://example.org','title':'fixture'}]}}
    p.queue.append((200,[event('response.output_item.added',output_index=0,item={**hosted,'status':'in_progress'}),event('response.web_search_call.searching',item_id='ws'),item_done(hosted),event('response.output_item.added',output_index=1,item={**MSG,'content':[]}),event('response.output_text.delta',output_index=1,delta='OK'),item_done(MSG,1),done([hosted,MSG])]))
    chunks=asyncio.run(p.call());acc=StreamAccumulator()
    for c in chunks:list(acc.feed(c))
    assert not acc.tool_calls()
    assert ''.join(c.text for c in chunks if isinstance(c,TextStreamChunk))=='OK'
    assert any(isinstance(c,ProviderStreamChunk) and c.commits_output for c in chunks)
    assert all('encrypted_content' not in json.dumps(dict(c.data)) for c in chunks if isinstance(c,ProviderStreamChunk))

@pytest.mark.parametrize('terminal',[event('response.failed',response={'error':{'code':'invalid_request_error','message':'secret-token-do-not-echo'}}),event('error',error={'code':'invalid_request_error'}),None])
def test_errors_and_disconnect_never_fake_success(upstream,terminal):
    p=upstream;p.queue.append((200,[item_done(REASON)]+([terminal] if terminal else [])))
    with pytest.raises(rb.ResponsesUpstreamError) as exc:asyncio.run(p.call())
    assert 'secret-token' not in str(exc.value)


def test_incomplete_length_and_missing_cache(upstream):
    p=upstream;p.queue.append((200,[event('response.output_text.delta',delta='partial'),event('response.incomplete',response={'incomplete_details':{'reason':'max_output_tokens'},'usage':{'input_tokens':30,'output_tokens':4}})]))
    chunks=asyncio.run(p.call());assert any(isinstance(c,FinishStreamChunk) and c.reason=='length' for c in chunks)
    assert not any(isinstance(c,ResponsesStateFinishChunk) for c in chunks)
    usage=next(c.usage for c in chunks if isinstance(c,FinishStreamChunk) and c.usage)
    assert usage.get('cached_tokens') is None
    assert rb.convert_usage({'input_tokens':100,'input_tokens_details':{'cached_tokens':0,'cache_write_tokens':64}})['cache_creation_input_tokens']==64


def test_native_history_owner_edit_encryption_fork(upstream):
    p=upstream;m={'role':'assistant','content':'OK'}
    m['metadata']={'responses_history':rm.pack_history(m,[REASON,MSG],user_id=p.uid,model=p.model,encrypted=True,k_conv=b'A'*32)}
    rm.store_display(m['metadata'],[{'event':'citations','citations':[{'url':'https://example.org'}]}],encrypted=True,k_conv=b'A'*32)
    assert 'opaque-fixture' not in json.dumps(m)
    assert rm.unpack_history(m,user_id='test-other',model=p.model,k_conv=b'A'*32) is None
    edited={**m,'content':'edited'};assert rm.unpack_history(edited,user_id=p.uid,model=p.model,k_conv=b'A'*32) is None
    with pytest.raises(ValueError):rm.unpack_history(m,user_id=p.uid,model=p.model,k_conv=b'B'*32)
    rm.rekey_history(m,user_id=p.uid,old_key=b'A'*32,new_key=b'B'*32)
    assert rm.unpack_history(m,user_id=p.uid,model=p.model,k_conv=b'B'*32).items==[REASON,MSG]
    trimmed=copy.deepcopy(m);trimmed['content']='shortened';rm.rekey_history(trimmed,user_id=p.uid,old_key=b'B'*32,new_key=b'C'*32)
    assert 'responses_history' not in trimmed['metadata']

from test_context_usage import path  # real product Runtime/FlopsRunner/SQLite/GET fixture
_HTTP_EVENTS = rb.iter_responses_events


def test_real_runner_store_restore_two_rounds_and_hosted_display(path, upstream, monkeypatch):
    from agent.conversation_system import flops_runner as fr
    p=path;u=upstream;u.directory()
    _,cred=store.read(u.uid,'credentials')
    assert store.compare_write(p.uid,{'credentials':None},{'credentials':(cred,None)})
    model=p.uid+':codex/fixture-codex'
    monkeypatch.setattr(rb,'iter_responses_events',_HTTP_EVENTS)
    monkeypatch.setattr(fr,'get_litellm_model_and_kwargs',aux.get_litellm_model_and_kwargs)
    monkeypatch.setattr(fr,'get_litellm_api_key',aux.get_litellm_api_key)
    async def go():
        a=p.runner();a.model_for_user=model;a.session.meta['model']=model
        u.queue.append((200,[item_done(REASON),item_done(CALL,1),done()]))
        assert await a.stream_llm()
        reply=await a.build_reply();a.session.append(reply);await a._sync_messages_and_touch()
        assert 'responses_history' in reply['metadata']
        assert reply['metadata']['llm']['cached_tokens']==1024
        a.session.append({'role':'tool','tool_call_id':'call_fixture','name':'fixture_add','content':'3'})
        await a._sync_messages_and_touch()
        b=p.runner(request='req-codex-restored');b.model_for_user=model
        hosted={'type':'web_search_call','id':'ws2','status':'completed','action':{'query':'fixture'}}
        u.queue.append((200,[item_done(hosted),item_done(MSG,1),done()]))
        assert await b.stream_llm()
        request=u.calls[-1][2]
        assert any(v.get('encrypted_content')=='opaque-fixture-only' for v in request['input'])
        assert [v['type'] for v in request['input'] if v.get('type') in ('function_call','function_call_output')]==['function_call','function_call_output']
        reply2=await b.build_reply();b.session.append(reply2);await b._sync_messages_and_touch()
        display=reply2['metadata']['responses_display']
        assert any(v['event']=='hosted_tool' for v in display)
        assert any(v['event']=='citations' for v in display)
        out=await p.get()
        assert out['context_usage']['basis']=='input_usage_plus_estimate'
        assert 'opaque-fixture-only' not in json.dumps(out)
        assert any(getattr(e,'kind',None)=='provider_activity' and e.payload['type']=='provider_activity' for e in p.frames)
    asyncio.run(go())


def test_real_http_cancel_reasoning_only_closes_stream(upstream):
    p=upstream
    sent=threading.Event();release=threading.Event()
    def continuing():
        yield event('response.reasoning_summary_text.delta',item_id='r',delta='Only summary')
        sent.set();release.wait(4)
    p.queue.append((200,continuing()))
    async def go():
        import server
        stream=await server._llm_stream_client.acompletion(model='openai/fixture-codex',api_key=p.cred['access_token'],flops_backend='codex',messages=[{'role':'user','content':'fixture'}])
        first=await anext(stream);assert isinstance(first,ReasoningStreamChunk)
        pending=asyncio.create_task(anext(stream))
        await asyncio.sleep(.02)  # let the fixture enter an actual socket read
        start=time.monotonic();pending.cancel()
        with pytest.raises(asyncio.CancelledError):await pending
        await stream.aclose();assert time.monotonic()-start < .5
    try:asyncio.run(go())
    finally:release.set()
    assert len(p.calls)==1


def test_gateway_model_owner_authorization_and_no_borrowed_credential(upstream):
    p=upstream;p.directory()
    assert not aux.get_litellm_api_key('test-other:codex/fixture-codex')
    assert not aux.get_litellm_api_key('codex/fixture-codex')
    assert p.model not in mc.build_user_catalog_map('test-other').values()
    assert p.model in mc.build_user_catalog_map(p.uid).values()
    assert not aux.get_litellm_model_and_kwargs('test-other:codex/fixture-codex')[1]['api_key']


def test_unknown_native_local_tool_never_silently_executes(upstream):
    p=upstream;p.queue.append((200,[event('response.output_item.added',item={'type':'local_shell_call','id':'unexpected'})]))
    with pytest.raises(rb.ResponsesUpstreamError,match='unsupported native'):asyncio.run(p.call())


def test_model_switch_never_replays_a_summary_as_hidden_reasoning(upstream):
    source=[{'role':'assistant','content':'A','reasoning_content':'visible summary','metadata':{'reasoning_kind':'summary'}},
            {'role':'assistant','content':'B','reasoning_content':'original DeepSeek reasoning'}]
    projected=[{k:v for k,v in m.items() if k!='metadata'} for m in source]
    out=rm.add_projection_markers(projected,source,'test-owner:deepseek/deepseek-chat')
    assert 'reasoning_content' not in out[0]
    assert out[1]['reasoning_content']=='original DeepSeek reasoning'


@pytest.mark.parametrize("declared,expected", [(None, True), (True, True), (False, False)])
def test_official_summary_parameter_default_and_explicit_false(upstream, declared, expected):
    p = upstream
    models = copy.deepcopy(MODELS)
    row = models["models"][0]
    if declared is None:
        row.pop("supports_reasoning_summary_parameter")
    else:
        row["supports_reasoning_summary_parameter"] = declared
    p.directory(models)
    assert catalog.model_metadata(p.model)["supports_reasoning_summaries"] is expected
    kwargs = thinking.thinking_kwargs_smart(p.model, user_strength="high")
    assert (kwargs.get("reasoning_summary") == "auto") is expected


def test_interrupted_refresh_status_catalog_and_config_agree(upstream):
    p = upstream
    p.directory()
    raw, cred = store.read(p.uid, "credentials")
    cred["refreshing"] = True
    assert store.compare_write(p.uid, {"credentials": raw}, {"credentials": (cred, None)})
    assert oauth.status(p.uid)["needs_reauth"]
    assert not catalog.has_connection(p.uid)
    assert not catalog.cached_models(p.uid)
    assert p.model not in mc.build_user_catalog_map(p.uid).values()
    assert catalog.model_window_info(p.model) == {"tokens": 32768, "source": "default", "is_fallback": True}
    with pytest.raises(store.CodexError, match="refresh_interrupted"):
        catalog.credential(p.uid)
    # A current refresh holder still keeps the unexpired access token usable.
    with store.locked(p.uid):
        assert catalog.has_connection(p.uid)
        assert len(catalog.cached_models(p.uid)) == 1
        assert catalog.credential(p.uid)["access_token"] == cred["access_token"]


def test_catalog_schema_selector_is_not_application_identity(upstream):
    from urllib.parse import urlsplit, parse_qs
    p = upstream
    p.directory()
    _, path, _, headers = p.calls[0]
    assert parse_qs(urlsplit(path).query) == {'client_version': ['0.170.0']}
    assert catalog.CATALOG_SCHEMA_VERSION != catalog.FLOPS_VERSION
    assert headers['User-Agent'] == 'Flops/0.1.5 (Codex integration)'
    assert headers['originator'] == 'flops'
    assert 'version' not in {k.lower() for k in headers}
    assert 'codex_cli' not in json.dumps(headers).lower()


@pytest.mark.parametrize('http_status, body, expected', [
    (200, {'models': []}, 'catalog_empty'),
    (200, {'models': [{**MODELS['models'][0], 'visibility': 'hide'}]}, 'catalog_no_visible_models'),
    (200, {'unrecognized': []}, 'invalid_catalog'),
    (200, {'error': {'message': 'fixture-private-upstream-echo'}}, 'catalog_unavailable'),
    (401, {'error': 'fixture-private-upstream-echo'}, 'catalog_unauthorized'),
    (403, {'error': 'fixture-private-upstream-echo'}, 'catalog_access_denied'),
    (429, {'error': 'fixture-private-upstream-echo'}, 'provider_rate_limited'),
])
def test_catalog_failure_retains_authorization_and_success_with_safe_status(upstream, http_status, body, expected):
    p = upstream
    first = p.directory()
    before = store.read(p.uid, 'credentials')[1]
    p.queue.append((http_status, body))
    with pytest.raises(store.CodexError, match=expected):
        catalog.refresh_models(p.uid)
    after = store.read(p.uid, 'credentials')[1]
    assert after['access_token'] == before['access_token']
    assert after['refresh_token'] == before['refresh_token']
    assert after['models'] == first['models'] and after['models_at'] == first['queried_at']
    state = oauth.status(p.uid)
    assert state['connected'] and state['model_ready'] and not state['needs_reauth']
    assert state['catalog_error'] == expected and state['catalog_checked_at'] > 0
    assert 'fixture-private-upstream-echo' not in json.dumps(state)
    assert 'access_token' not in json.dumps(state)
    p.directory()
    assert oauth.status(p.uid)['catalog_error'] is None


def test_catalog_real_management_routes_keep_connected_separate_from_ready(upstream):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agent.llm_system import codex_api
    p = upstream
    app = FastAPI()
    app.include_router(codex_api.router)
    app.dependency_overrides[codex_api.get_current_user_id] = lambda: p.uid
    headers = {'X-Flops-Codex-Action': '1', 'Origin': 'https://flops.xenotech.studio'}
    with TestClient(app) as client:
        p.queue.append((200, {'models': []}))
        response = client.post('/api/user/codex/refresh-models', headers=headers)
        assert response.status_code == 502 and response.json()['detail'] == 'catalog_empty'
        state = client.get('/api/user/codex/status', headers=headers).json()
        assert state['connected'] and not state['model_ready'] and state['model_count'] == 0
        assert state['catalog_error'] == 'catalog_empty'
        p.queue.append((200, MODELS))
        state = client.post('/api/user/codex/refresh-models', headers=headers).json()
        assert state['connected'] and state['model_ready'] and state['model_count'] == 1
        assert state['catalog_error'] is None
        assert all(call[0] == 'GET' for call in p.calls)
        app.dependency_overrides[codex_api.get_current_user_id] = lambda: 'test-other'
        assert client.get('/api/user/codex/status', headers=headers).json()['model_count'] == 0


def test_post_login_discovery_never_mutates_existing_model_choices(upstream, monkeypatch):
    from agent.llm_system import codex_api
    p = upstream
    def forbidden(*args, **kwargs):
        pytest.fail('Catalog discovery must not change saved model/provider choices')
    monkeypatch.setattr(mc, 'ensure_models_allowlisted', forbidden)
    monkeypatch.setattr(mc, 'ensure_provider_allowlisted', forbidden)
    p.queue.append((200, MODELS))
    result = codex_api._connected_catalog(p.uid, {'connected': True, 'pending': {'state': 'completed'}})
    assert result['connected'] and result['model_ready'] and result['model_count'] == 1


def test_catalog_error_write_cannot_resurrect_disconnected_credentials(upstream, monkeypatch):
    p = upstream
    def disconnect_during_get(*args):
        oauth.disconnect(p.uid)
        raise store.CodexError('catalog_empty', 502)
    monkeypatch.setattr(catalog, '_get', disconnect_during_get)
    with pytest.raises(store.CodexError, match='catalog_empty'):
        catalog.refresh_models(p.uid)
    assert not oauth.status(p.uid)['connected']
    assert store.read(p.uid, 'credentials')[1] is None


def test_declared_codex_ultra_is_preserved_and_forwarded_only_when_available(upstream):
    p = upstream
    rows = copy.deepcopy(MODELS)
    rows['models'][0]['supported_reasoning_levels'].extend([{'effort': 'ultra'}, {'effort': 'unrecognized-fixture'}])
    p.directory(rows)
    assert catalog.model_reasoning_efforts(p.model) == ['low', 'high', 'ultra']
    assert thinking.supported_strengths_for_model(p.model) == ['low', 'high', 'ultra']
    assert thinking.default_thinking_strength_for_model(p.model) == 'low'
    kwargs = thinking.thinking_kwargs_smart(p.model, user_strength='ultra')
    assert kwargs['reasoning_effort'] == 'ultra'
    p.queue.append((200, [item_done(MSG), done()]))
    asyncio.run(p.call(**kwargs))
    assert p.calls[-1][2]['reasoning']['effort'] == 'ultra'
    assert 'ultra' not in thinking.supported_strengths_for_model('test-other:codex/fixture-codex')


def test_catalog_170_refresh_adds_62_without_changing_selections(upstream, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from urllib.parse import parse_qs, urlsplit
    from agent.llm_system import codex_api

    p = upstream
    monkeypatch.setattr(mc.redis_clients, 'redis_client_user', p.r)
    p.directory()
    mc.set_user_allowlist(p.uid, [p.model])
    mc.set_user_provider_allowlist(p.uid, ['codex'])
    mc.set_user_selected_model(p.uid, p.model)
    keys = [mc._get_user_allowlist_key(p.uid), mc._get_user_provider_allowlist_key(p.uid),
            mc._get_model_pref_key(p.uid)]
    choices_before = {key: p.r.get(key) for key in keys}
    rows = copy.deepcopy(MODELS['models'])
    for slug, window in [('gpt-6.2-sol', 500000), ('gpt-6.2-astra', 272000)]:
        rows.append({**MODELS['models'][0], 'slug': slug, 'display_name': slug,
                     'minimal_client_version': '0.166.0', 'context_window': window,
                     'future_catalog_field': {'ignored': True}})
    rows.extend([{'slug': 'hidden-fixture', 'visibility': 'hide'}, {'slug': '  '}, {}])
    p.queue.append((200, {'models': rows}))
    app = FastAPI()
    app.include_router(codex_api.router)
    app.dependency_overrides[codex_api.get_current_user_id] = lambda: p.uid
    with TestClient(app) as client:
        response = client.post('/api/user/codex/refresh-models', headers={
            'X-Flops-Codex-Action': '1', 'Origin': 'https://flops.xenotech.studio'})
    assert response.status_code == 200
    assert response.json()['model_count'] == 3
    assert [m['slug'] for m in catalog.cached_models(p.uid)] == [
        'fixture-codex', 'gpt-6.2-sol', 'gpt-6.2-astra']
    config = mc.get_model_config_payload(p.uid)
    for slug in ('gpt-6.2-sol', 'gpt-6.2-astra'):
        mid = f'{p.uid}:codex/{slug}'
        assert mid in config['all_models'].values()
        assert mid not in config['available_models'].values()
    assert config['selected_model'] == p.model
    assert {key: p.r.get(key) for key in keys} == choices_before
    assert not catalog.cached_models('test-codex-other-owner')
    assert len(p.calls) == 2
    for method, path, body, headers in p.calls:
        assert method == 'GET' and body is None
        assert parse_qs(urlsplit(path).query) == {'client_version': ['0.170.0']}
        assert headers['User-Agent'] == 'Flops/0.1.5 (Codex integration)'

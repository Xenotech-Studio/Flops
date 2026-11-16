"""SIWC cache semantics and bounded diagnostics; all data and stores are isolated."""
import asyncio
import copy
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from agent.llm_system import cache_diagnostics as diag, responses_backend as rb, siwc_stream
from agent.llm_system.deepseek_responses import DEEPSEEK_BACKEND_CONFIG
from agent.llm_system.zhipu_responses import ZHIPU_BACKEND_CONFIG
from agent.llm_system.stream_chunks import openai_chunk_to_stream_chunks
from agent.usage_system.metering import build_llm_call_meta, parse_usage_mapping, extract_context_cache_stats_from_usage


def history():
    return [{'role':'system','content':'stable policy'},
            {'role':'user','content':'stable reference'},
            {'role':'assistant','content':'done'},
            {'role':'system','content':'message metadata 1'},
            {'role':'user','content':'continue'}]


def test_siwc_appended_metadata_preserves_wire_prefix_and_authority():
    first=history();later=first+[{'role':'assistant','content':'done'},
        {'role':'system','content':'message metadata 2'}, {'role':'user','content':'continue again'}]
    untouched=copy.deepcopy(later)
    a,_=siwc_stream.build_responses_payload({'model':'gpt-6.1-sol','messages':first})
    b,_=siwc_stream.build_responses_payload({'model':'gpt-6.1-sol','messages':later})
    assert a['instructions']==b['instructions']=='stable policy'
    assert b['input'][:len(a['input'])]==a['input']
    assert [m['role'] for m in b['input']]==['user','assistant','developer','user','assistant','developer','user']
    assert b['input'][2]['content'][0]['text']=='message metadata 1'
    assert later==untouched
    # The previous conversion demonstrably put the new metadata before every input item.
    old_a=rb.split_instructions_and_input(first)[0]
    old_b=rb.split_instructions_and_input(later)[0]
    assert old_a!=old_b and 'message metadata 2' in old_b


@pytest.mark.parametrize('config',[DEEPSEEK_BACKEND_CONFIG,ZHIPU_BACKEND_CONFIG])
def test_existing_non_siwc_backends_keep_original_wire(config):
    a,_=rb.build_responses_payload({'model':'fixture','messages':history()},config)
    assert a['instructions']=='stable policy\n\nmessage metadata 1'
    assert [m['role'] for m in a['input']]==['user','assistant','user']


def test_tools_dynamic_instructions_and_visible_summary_do_not_change_roles():
    messages=history()+[{'role':'assistant','content':None,'reasoning_content':'visible summary never hidden',
      'tool_calls':[{'id':'call_fixture','type':'function','function':{'name':'fixture','arguments':'{"a":1}'}}]},
      {'role':'tool','tool_call_id':'call_fixture','content':'tool result'},
      {'role':'developer','content':'new device visibility applies now'}]
    payload,_=siwc_stream.build_responses_payload({'model':'gpt-6.1-sol','messages':messages,
        'reasoning_effort':'xhigh','reasoning_summary':'auto'})
    call,result,update=payload['input'][-3:]
    assert call['type']=='function_call' and call['arguments']=='{"a":1}'
    assert result['type']=='function_call_output' and result['call_id']==call['call_id']
    assert update['role']=='developer' and update['content'][0]['text']=='new device visibility applies now'
    assert 'visible summary never hidden' not in json.dumps(payload)
    assert payload['reasoning']=={'effort':'xhigh','summary':'auto'}
    assert payload['store'] is False


def test_age_based_tool_projection_still_trims_and_changes_its_original_position():
    from agent.conversation_system.compress import _projection_config
    cfg=_projection_config();messages=history()
    for n in range(cfg.proj_recent_tool_full_count):
        messages.extend([{'role':'assistant','content':None,'tool_calls':[{'id':str(n),'type':'function','function':{'name':'fixture','arguments':'{}'}}]},
                         {'role':'tool','tool_call_id':str(n),'content':f'item-{n}:'+'q'*8000}])
    def project(ms):
        return cfg.expand_canonical_to_llm_messages(ms,format_metadata=lambda _: '',tool_tiers=cfg.compute_tool_tiers(ms))
    before=project(messages)
    after=project(messages+[{'role':'assistant','content':None,'tool_calls':[{'id':'new','type':'function','function':{'name':'fixture','arguments':'{}'}}]},
                           {'role':'tool','tool_call_id':'new','content':'new result'}])
    old=next(m['content'] for m in before if m.get('tool_call_id')=='0')
    trimmed=next(m['content'] for m in after if m.get('tool_call_id')=='0')
    assert len(trimmed)<len(old)
    a,_=siwc_stream.build_responses_payload({'messages':before});b,_=siwc_stream.build_responses_payload({'messages':after})
    assert a['instructions']==b['instructions']
    changed=next(i for i,(x,y) in enumerate(zip(a['input'],b['input'])) if x!=y)
    assert a['input'][changed]['type']=='function_call_output'


@pytest.mark.parametrize('value',[0,64,None,'missing',True,-1])
def test_write_counts_and_retention_survive_seam_and_message_metadata(value):
    details={'cached_tokens':128,'cache_write_tokens_details':{'ttl_30m_tokens':0,'ttl_12h_tokens':64,'secret':'never copy'}}
    if value!='missing':details['cache_write_tokens']=value
    converted=rb.convert_usage({'input_tokens':1000,'output_tokens':4,'total_tokens':1004,'input_tokens_details':details})
    finish=openai_chunk_to_stream_chunks({'choices':[],'usage':converted})[0]
    stats=extract_context_cache_stats_from_usage(finish.usage)
    meta=build_llm_call_meta('test-cache-owner:siwc/fixture',parse_usage_mapping(finish.usage),stats)
    assert meta['cached_tokens']==128
    assert meta['cache_hit_rate']==0.128
    assert meta['cache_creation_input_tokens']==(value if type(value) is int and value>=0 else None)
    assert meta['cache_write_tokens_details']=={'ttl_30m_tokens':0,'ttl_12h_tokens':64}
    assert 'never copy' not in json.dumps(meta)


@pytest.mark.parametrize('details,expected',[({'cache_write_tokens':0},0),({'cache_write_tokens':72},72),({},None),({'cache_creation_input_tokens':0,'cache_write_tokens':72},0)])
def test_raw_responses_write_alias_is_not_a_cache_read(details,expected):
    stats=extract_context_cache_stats_from_usage({'input_tokens_details':details})
    assert stats['cache_creation_input_tokens']==expected and stats['cached_tokens'] is None


@pytest.fixture
def scope(tmp_path,monkeypatch):
    path=tmp_path/'scope.json';monkeypatch.setattr(diag,'_CONTROL',path)
    config={'user_id':'test-cache-owner','conversation_id':'test-conversation','nonce':'a'*32,
            'expires_at':time.time()+300,'max_requests':4,'used':0}
    def write(**kw):
        path.write_text(json.dumps({**config,**kw}));path.chmod(0o600)
    write()
    def probe(**kw):return diag.for_request(**{'user_id':'test-cache-owner','conversation_id':'test-conversation','model_id':'test-cache-owner:siwc/fixture',
                    'run_id':'test-run','request_id':'test-request','step':1,**kw})
    return path,write,probe


def test_scope_is_off_by_default_owner_bound_and_expires(scope):
    path,write,probe=scope
    assert probe(user_id='test-other') is None
    assert probe(model_id='test-other:siwc/fixture') is None
    assert probe(conversation_id='other-conversation') is None
    assert probe(model_id='test-cache-owner:codex/fixture') is None
    assert json.loads(path.read_text())['used']==0
    write(expires_at=time.time()-1);assert probe() is None
    write(expires_at=time.time()+7200);assert probe() is None
    path.unlink();assert probe() is None


def test_scope_concurrent_reservations_are_bounded(scope):
    path,write,probe=scope
    with ThreadPoolExecutor(max_workers=8) as pool:items=list(pool.map(lambda _:probe(),range(30)))
    actual=[p for p in items if p is not None]
    assert len(actual)==4 and sorted(p.sample for p in actual)==[1,2,3,4]
    assert json.loads(path.read_text())['used']==4


def test_observation_is_hashes_structure_and_allowlisted_usage_only(scope):
    _,_,get=scope;p=get();assert p is not None
    payload={'model':'fixture','instructions':'private-system-content','input':[
        {'role':'user','content':[{'type':'input_text','text':'private-user-content'}]},
        {'type':'function_call','arguments':'private-tool-arguments'},
        {'type':'reasoning','encrypted_content':'private-encrypted-content','summary':'private-summary'}],
        'tools':[{'type':'function','name':'private-tool-name','parameters':{'private-property':1}}],
        'reasoning':{'effort':'high','summary':'auto'}}
    p.request(payload)
    p.terminal({'type':'response.completed','response':{'id':'private-account-identifier','output':'private-output',
          'usage':{'input_tokens':1000,'input_tokens_details':{'cached_tokens':0,'cache_write_tokens':640,'account':'private-account'}}}})
    data=p.path.read_text()
    for secret in ['private-','test-cache-owner','test-conversation','test-run','test-request']:assert secret not in data
    rows=[json.loads(s) for s in data.splitlines()];assert len(rows)==2
    assert rows[1]['usage']['input_tokens_details']=={'cached_tokens':0,'cache_write_tokens':640}
    assert os.stat(p.path).st_mode & 0o077 == 0


def test_real_client_transports_developer_in_place_and_consumes_private_probe(scope,monkeypatch):
    import server
    _,_,get=scope;probe=get();captured=[]
    async def handler(request):
        payload=json.loads(request.content);captured.append(payload)
        events=[{'type':'response.output_text.delta','delta':'OK'},
                {'type':'response.completed','response':{'usage':{'input_tokens':1200,'output_tokens':1,'input_tokens_details':{'cached_tokens':1024,'cache_write_tokens':128}}}}]
        return httpx.Response(200,headers={'content-type':'text/event-stream'},content=''.join('data: '+json.dumps(e)+'\n\n' for e in events))
    original=httpx.AsyncClient
    def client(*args,**kwargs):
        kwargs.pop('proxy',None);kwargs['transport']=httpx.MockTransport(handler);return original(*args,**kwargs)
    monkeypatch.setattr(rb.httpx,'AsyncClient',client)
    async def run():
        stream=await server._llm_stream_client.acompletion(model='openai/fixture',api_key='test-fixture-only',flops_backend='siwc',
            messages=history(),**{diag.CACHE_DIAGNOSTIC_KWARG:probe})
        try:return [c async for c in stream]
        finally:await stream.aclose()
    chunks=asyncio.run(run());assert chunks
    assert diag.CACHE_DIAGNOSTIC_KWARG not in json.dumps(captured)
    assert captured[0]['input'][2]['role']=='developer'
    rows=[json.loads(s) for s in probe.path.read_text().splitlines()]
    assert [r['kind'] for r in rows]==['request','terminal']
    assert rows[1]['usage']['input_tokens_details']=={'cached_tokens':1024,'cache_write_tokens':128}


def test_unsafe_diagnostic_files_are_ignored(scope, tmp_path):
    path, write, probe = scope
    path.chmod(0o644)
    assert probe() is None
    write()
    p = probe()
    assert p is not None
    p.path.write_text('unchanged')
    p.path.chmod(0o644)
    p.request({'instructions': 'secret'})
    assert p.path.read_text() == 'unchanged'
    path.unlink()
    target = tmp_path / 'other.json'
    target.write_text('{}')
    path.symlink_to(target)
    assert probe() is None
    assert target.read_text() == '{}'


# Reuse the isolated real product runtime fixture; no production credentials or stores.
from test_context_usage import path as runtime_path


def test_runner_binds_probe_to_actual_request_and_preserves_message_metadata(runtime_path, scope, monkeypatch):
    import agent.llm_system.responses_backend as responses
    from test_context_usage import complete
    p = runtime_path
    control, write, _ = scope
    write(user_id=p.uid, conversation_id=p.cid)
    p.behavior.update(tools=False)
    original = responses.iter_responses_events
    async def events(payload, token, config):
        async for event in original(payload, token, config):
            if event.get('type') == 'response.completed':
                event['response']['usage']['input_tokens_details'] = {
                    'cached_tokens': 1024, 'cache_write_tokens': 2048,
                    'cache_write_tokens_details': {'ttl_30m_tokens': 2048}}
            yield event
    monkeypatch.setattr(responses, 'iter_responses_events', events)
    async def run():
        runner = p.runner()
        await complete(p, runner)
        llm = runner.session.messages[-1]['metadata']['llm']
        assert llm['cached_tokens'] == 1024
        assert llm['cache_creation_input_tokens'] == 2048
        assert llm['cache_write_tokens_details'] == {'ttl_30m_tokens': 2048}
        restored = p.rt.load_session_sync(p.cid, owner_id=p.uid)
        assert restored.messages[-1]['metadata']['llm'] == llm
        assert diag.CACHE_DIAGNOSTIC_KWARG not in json.dumps(p.wire)
    asyncio.run(run())
    assert json.loads(control.read_text())['used'] == 1
    rows = [json.loads(line) for line in (control.parent / ('flops-siwc-cache-wire-' + 'a'*32 + '.jsonl')).read_text().splitlines()]
    assert [row['kind'] for row in rows] == ['request', 'terminal']
    assert rows[1]['usage']['input_tokens_details']['cache_write_tokens'] == 2048

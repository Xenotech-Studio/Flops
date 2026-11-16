"""Codex cache fidelity through the product runner, singleton and real isolated HTTP."""
import asyncio
import json
import time
from uuid import UUID
import pytest
from agent.llm_system import codex_stream as codex, responses_backend as rb, cache_diagnostics as diag
from agent.usage_system.metering import extract_context_cache_stats_from_usage, parse_usage_mapping, build_llm_call_meta
from flops_agent import FinishStreamChunk
from test_codex_backend import (upstream, path, done, item_done, MSG, REASON, CALL,
                               test_real_runner_store_restore_two_rounds_and_hosted_display as run_two_rounds)
from agent.llm_system.responses_metadata import NativeHistory


def history():
    return [{'role':'system','content':'Stable system'}, {'role':'developer','content':'Leading policy'},
            {'role':'user','content':'First user'}, {'role':'assistant','content':'First answer'},
            {'role':'system','content':'Current message metadata'}, {'role':'user','content':'Next user'}]


def test_history_metadata_stays_at_its_position_with_native_reasoning_and_calls(upstream):
    p=upstream;messages=history()
    messages[3]['_responses_history']=NativeHistory(items=[REASON,CALL],message_fingerprint='fixture')
    p.queue.append((200,[item_done(MSG),done()]))
    asyncio.run(p.call(messages))
    body=p.calls[-1][2]
    assert body['instructions']=='Stable system\n\nLeading policy'
    assert [x['type'] for x in body['input']]==['message','reasoning','function_call','message','message']
    assert body['input'][3]['role']=='developer'
    assert body['input'][3]['content'][0]['text']=='Current message metadata'
    assert body['input'][1]['encrypted_content']==REASON['encrypted_content']
    assert 'id' not in body['input'][1]
    assert 'prompt_cache_key' not in body
    assert 'session-id' not in {k.lower():v for k,v in p.calls[-1][3].items()}


def test_append_new_user_metadata_does_not_rewrite_previous_instructions_or_items():
    a,_=rb.build_responses_payload({'messages':history()},codex.CODEX_BACKEND_CONFIG)
    b,_=rb.build_responses_payload({'messages':history()+[{'role':'assistant','content':'answer'},
                   {'role':'system','content':'New time/device facts'}, {'role':'user','content':'third'}]},codex.CODEX_BACKEND_CONFIG)
    assert a['instructions']==b['instructions']
    assert b['input'][:len(a['input'])]==a['input']
    assert b['input'][-2]['role']=='developer'
    assert b['input'][-2]['content'][0]['text']=='New time/device facts'


def test_runner_restored_request_keeps_tenant_bound_affinity_over_real_transport(path,upstream,monkeypatch):
    run_two_rounds(path,upstream,monkeypatch)
    requests=[c for c in upstream.calls if c[0]=='POST'];assert len(requests)==2
    key=codex.session_cache_key(path.uid,path.cid)
    assert str(UUID(key))==key and path.uid not in key and path.cid not in key
    for _,_,body,headers in requests:
        headers={k.lower():v for k,v in headers.items()}
        assert body['prompt_cache_key']==key
        assert headers['session-id']==headers['thread-id']==key
        assert headers['user-agent'].startswith('Flops/') and headers['originator']=='flops'
    assert codex.session_cache_key('test-other-owner',path.cid)!=key
    assert codex.session_cache_key(path.uid,'test-other-conversation')!=key


@pytest.mark.parametrize('value',[None,'',True,'arbitrary','unsafe\r\nAuthorization: injected'])
def test_unvalidated_session_keys_cannot_inject_headers(value):
    assert codex._session_headers({'prompt_cache_key':value})=={}


@pytest.mark.parametrize('cached',[0,24832,None,'absent'])
def test_real_completed_usage_preserves_zero_nonzero_unknown(upstream,cached):
    p=upstream;details={'cache_write_tokens':0}
    if cached!='absent':details['cached_tokens']=cached
    p.queue.append((200,[item_done(MSG),done(input_tokens=262800,output_tokens=313,total_tokens=263113,input_tokens_details=details)]))
    chunks=asyncio.run(p.call());usage=next(c.usage for c in chunks if isinstance(c,FinishStreamChunk) and c.usage)
    stats=extract_context_cache_stats_from_usage(usage)
    assert stats['cached_tokens']==(cached if type(cached) is int else None)
    assert stats['cache_creation_input_tokens']==0
    meta=build_llm_call_meta('test-owner:codex/fixture',parse_usage_mapping(usage),stats)
    if type(cached) is int:assert meta['cache_hit_rate']==pytest.approx(cached/262800,abs=0.00005)
    else:assert meta.get('cache_hit_rate') is None


def test_codex_natural_observation_is_separately_scoped_and_sanitized(tmp_path,monkeypatch,upstream):
    control=tmp_path/'codex-observe.json';other=tmp_path/'siwc-observe.json'
    monkeypatch.setattr(diag,'_CODEX_CONTROL',control);monkeypatch.setattr(diag,'_CONTROL',other)
    control.write_text(json.dumps({'user_id':'test-owner','conversation_id':'test-cid','nonce':'b'*32,
      'expires_at':time.time()+60,'max_requests':1,'used':0}));control.chmod(0o600)
    kw=dict(user_id='test-owner',conversation_id='test-cid',model_id='test-owner:codex/fixture',run_id='test-run',request_id='test-request',step=1)
    assert diag.for_request(**{**kw,'model_id':'test-owner:siwc/fixture'}) is None
    assert diag.for_request(**{**kw,'user_id':'test-other'}) is None
    assert diag.for_request(**{**kw,'conversation_id':'test-other-cid'}) is None
    probe=diag.for_request(**kw);assert probe is not None
    assert diag.for_request(**kw) is None
    p=upstream;p.queue.append((200,[item_done(MSG),done(input_tokens=2000,output_tokens=2,input_tokens_details={'cached_tokens':0})]))
    asyncio.run(p.call([{'role':'user','content':'secret-body-never-store'}],**{diag.CACHE_DIAGNOSTIC_KWARG:probe}))
    rows=[json.loads(x) for x in probe.path.read_text().splitlines()]
    assert [x['kind'] for x in rows]==['request','terminal']
    assert rows[1]['usage']['input_tokens_details']['cached_tokens']==0
    assert 'cache_write_tokens' not in rows[1]['usage']['input_tokens_details']
    assert not any(x in probe.path.read_text() for x in ['secret-body','test-owner','test-cid','opaque-fixture','access_token'])
    assert diag.CACHE_DIAGNOSTIC_KWARG not in p.calls[-1][2]
    control.unlink();assert diag.for_request(**kw) is None

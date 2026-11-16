"""Synthetic provider shapes through real projection/runtime. No paid X requests."""
import asyncio
import copy
import json

import httpx
import pytest

from agent.llm_system import responses_metadata as rm
from agent.llm_system.x_research_display import merge_display, safe_event
from agent.conversation_system.x_research_view import live_message
from agent.crypto_system.sse_crypto import encrypt_sse_frame
from test_x_research import env, product, MESSAGE, REASON, USAGE


@pytest.mark.parametrize('kind,field', [('custom_tool_call','input'),('x_search_call','arguments')])
def test_native_json_arguments_keep_real_scope_and_drop_unapproved_fields(kind, field):
    args={'query':'from:fixture evidence','mode':'Latest','usernames':['fixture'],
          'from_date':'2026-01-01','to_date':'2026-01-03','post_id':12345678901234567890,
          'thread_url':'https://x.com/fixture/status/123','limit':20,'enable_image_understanding':False,
          'api_key':'PRIVATE_FIXTURE','encrypted_content':'OPAQUE_FIXTURE','credentials':{'token':'PRIVATE'}}
    display=rm.hosted_display({'id':'tool-1','call_id':'xs_fixture','type':kind,'name':'x_keyword_search',
        'status':'completed',field:json.dumps(args),'output':{'result_count':0,'summary':'Explicit fixture result',
        'authorization':'PRIVATE_OUTPUT','posts':[{'private':'not a public projection'}]}},2)
    assert display['arguments']['post_id']=='12345678901234567890'
    assert display['arguments']['query']==args['query'] and display['arguments']['limit']==20
    assert display['arguments']['enable_image_understanding'] is False
    assert display['result']=={'result_count':0,'summary':'Explicit fixture result'}
    assert display['output_index']==2 and display['call_id']=='xs_fixture'
    assert 'PRIVATE' not in json.dumps(display) and 'OPAQUE' not in json.dumps(display)
    assert 'posts' not in display['result']


def test_action_and_sparse_items_never_invent_per_tool_results():
    legacy=rm.hosted_display({'id':'a','type':'x_search_call','action':{'query':'fixture','sources':[
        {'url':'https://x.com/fixture/status/1','title':'Direct tool source'}]}},1)
    assert legacy['arguments']=={'query':'fixture'} and legacy['sources']
    assert 'result' not in legacy
    malformed=rm.hosted_display({'id':'b','type':'custom_tool_call','name':'x_thread_fetch',
        'input':'not JSON, must not leak raw','encrypted_content':'hidden'},2)
    assert 'arguments' not in malformed and 'result' not in malformed
    safe=safe_event({'event':'hosted_tool','arguments':{'url':'https://fixture/?api_key=secret',
        'query':'Bearer abcdef-secret','post_id':'123'},'raw':{'secret':True},'result':{'summary':'sk-'+'A'*24}})
    assert safe=={'event':'hosted_tool','arguments':{'post_id':'123'}}


def test_identity_deltas_and_terminal_updates_merge_without_repeating_cards():
    result=merge_display([
        {'event':'hosted_tool','id':'actual-id','call_id':'xs_fixture','output_index':3,'type':'custom_tool_call','name':'x_semantic_search','status':'in_progress'},
        {'event':'hosted_tool','id':'3','output_index':3,'status':'searching'},
        {'event':'hosted_tool','item_id':'actual-id','arguments':{'query':'fixture'}},
        {'event':'hosted_tool','call_id':'xs_fixture','status':'completed','arguments':{'from_date':'2026-01-01'}},
        {'event':'hosted_tool','id':'actual-id','status':'in_progress'},
    ])
    assert len(result)==1 and result[0]['status']=='completed'
    assert result[0]['arguments']=={'query':'fixture','from_date':'2026-01-01'}
    assert len(merge_display([{'event':'hosted_tool'},{'event':'hosted_tool'}]))==2
    bridged=merge_display([{'event':'hosted_tool','id':'item-id','status':'in_progress'},
        {'event':'hosted_tool','call_id':'call-id','arguments':{'query':'fixture'}},
        {'event':'hosted_tool','id':'item-id','call_id':'call-id','status':'completed'}])
    assert len(bridged)==1 and bridged[0]['arguments']=={'query':'fixture'}


@pytest.mark.parametrize('encrypted',[False,True])
def test_legacy_native_reconstruction_is_authorized_safe_and_does_not_write(encrypted, monkeypatch):
    monkeypatch.setattr(rm,'_service_key',lambda:b'S'*32)
    user='test-display-owner';model=user+':xai/grok-4.7';key=b'C'*32 if encrypted else None
    message={'role':'assistant','content':'Existing answer','metadata':{}}
    native=[REASON,{'id':'call-old','type':'custom_tool_call','name':'x_thread_fetch','status':'completed',
        'input':json.dumps({'post_id':'123','thread_url':'https://x.com/fixture/status/123','secret':'HIDDEN'})}]
    message['metadata']['responses_history']=rm.pack_history(message,native,user_id=user,model=model,encrypted=encrypted,k_conv=key)
    old=[{'event':'hosted_tool','id':'call-old','type':'custom_tool_call','name':'x_thread_fetch','status':'completed'},
         {'event':'hosted_tool','id':'1','type':'custom_tool_call','status':'in_progress'}]
    rm.store_display(message['metadata'],old,encrypted=encrypted,k_conv=key)
    before=copy.deepcopy(message)
    result=rm.project_research_display(message['metadata'],message=message,user_id=user,model=model,k_conv=key)
    assert message==before
    assert len(result['responses_display'])==1
    assert result['responses_display'][0]['arguments']['post_id']=='123'
    assert not {'responses_history','responses_display_ciphertext'}&result.keys()
    assert not any(s in json.dumps(result) for s in ('opaque-fixture','HIDDEN','encrypted_content'))
    for other in [user+'-other']:
        denied=rm.project_research_display(message['metadata'],message=message,user_id=other,model=model,k_conv=key)
        assert not any('arguments' in event for event in denied['responses_display'])
    edited={**message,'content':'Edited answer'}
    mismatch=rm.project_research_display(edited['metadata'],message=edited,user_id=user,model=model,k_conv=key)
    assert not any('arguments' in event for event in mismatch['responses_display'])
    if encrypted:
        for invalid in (None,b'Z'*32):
            with pytest.raises(ValueError):rm.project_research_display(message['metadata'],message=message,user_id=user,model=model,k_conv=invalid)


def test_live_encrypted_projection_keeps_parameters_and_merges_updates():
    key=b'L'*32
    frames=[{'type':'provider_activity','event':'hosted_tool','provider_type':'custom_tool_call','id':'live-id',
             'name':'x_user_search','status':'in_progress','arguments':{'query':'fixture','count':3,'api_key':'HIDDEN'}},
            {'type':'provider_activity','event':'hosted_tool','provider_type':'custom_tool_call','id':'live-id','status':'completed'}]
    chunks=[encrypt_sse_frame('data: '+json.dumps(f)+'\n\n',key) for f in frames]
    message=live_message(chunks,run_id='test-live',encrypted=True,k_conv=key)
    result=message['metadata']['responses_display']
    assert len(result)==1 and result[0]['arguments']=={'query':'fixture','count':3}
    assert result[0]['status']=='completed' and 'HIDDEN' not in json.dumps(message)
    with pytest.raises(ValueError):live_message(chunks,run_id='test-live',encrypted=True,k_conv=None)


def test_hosted_status_without_index_keeps_distinct_ids_and_input_done_is_not_completion(monkeypatch):
    from agent.llm_system import responses_backend as rb, xai_responses
    item={'type':'custom_tool_call','id':'item-a','name':'x_keyword_search','status':'in_progress','input':''}
    async def events(*args):
        yield {'type':'response.custom_tool_call.searching','item_id':'item-a'}
        yield {'type':'response.custom_tool_call.searching','item_id':'item-b'}
        yield {'type':'response.output_item.added','output_index':1,'item':item}
        yield {'type':'response.custom_tool_call_input.done','item_id':'item-a','input':'{"query":"Fixture query"}'}
        yield {'type':'response.completed','response':{'status':'completed','output':[MESSAGE], 'usage':USAGE}}
    monkeypatch.setattr(rb,'iter_responses_events',events)
    async def read():return [c async for c in rb.iter_chat_chunks({},'fixture',xai_responses.XAI_BACKEND_CONFIG)]
    chunks=asyncio.run(read())
    display=[{'event':c['_flops_provider_event']['event'],**c['_flops_provider_event']['data']} for c in chunks if c.get('_flops_provider_event',{}).get('event')=='hosted_tool']
    assert all('output_index' not in x for x in display[:2])
    result=merge_display(display);assert len(result)==2
    assert result[0]['arguments']=={'query':'Fixture query'} and result[0]['status']=='in_progress'


@pytest.mark.parametrize('kind,field,event_name',[('custom_tool_call','input','custom_tool_call_input'),('x_search_call','arguments','function_call_arguments')])
def test_real_runtime_http_inputs_and_legacy_authorized_read(env,monkeypatch,kind,field,event_name):
    p=env;p.enable();p.app.dependency_overrides[p.server.get_current_user_id]=p.auth
    p.app.add_api_route('/api/conversations/{conversation_id}/subagent_view',p.server.get_subagent_conversation_view,methods=['POST'])
    args=json.dumps({'query':'Fixture actual streamed query','mode':'Latest','count':3,'api_key':'HIDDEN'})
    item={'type':kind,'id':'tool-http','call_id':'xs_fixture','name':'x_keyword_search','status':'in_progress',field:''}
    final={**item,'status':'completed',field:args}
    records=[{'type':'response.output_item.added','output_index':1,'item':item},
        {'type':'response.'+event_name+'.delta','item_id':item['id'],'output_index':1,'delta':args[:12]},
        {'type':'response.'+event_name+'.delta','item_id':item['id'],'output_index':1,'delta':args[12:]},
        {'type':'response.'+event_name+'.done','item_id':item['id'],'output_index':1,field:args},
        {'type':'response.'+kind+'.completed','item_id':item['id'],'output_index':1},
        {'type':'response.output_item.done','output_index':1,'item':final},
        {'type':'response.completed','response':{'id':'resp-fixture','status':'completed','output':[REASON,final,MESSAGE],'usage':USAGE}}]
    p.queue.append((200,records))
    async def exercise():
        started=await p.invoke(title='Fixture details',prompt='Fixture research',track='none');await p.finish(started)
        cid=started['session_id'];path=f'/api/conversations/{p.parent}/subagent_view';body={'target':cid,'agent_type':'grok'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app),base_url='http://fixture') as client:
            response=await client.post(path,json=body);assert response.status_code==200,response.text
            view=response.json();display=view['messages_full'][-1]['metadata']['responses_display']
            calls=[d for d in display if d['event']=='hosted_tool'];assert len(calls)==1,calls
            assert calls[0]['arguments']=={'query':'Fixture actual streamed query','mode':'Latest','count':3}
            assert 'result' not in calls[0] and 'HIDDEN' not in response.text
            assert view['research_usage']['x_posts_fetched']==44
            assert (await client.post(path,json=body,headers={'x-user':p.user+'-other'})).status_code==404
            # Simulate an already saved v1 projection, retaining its actual encrypted native state.
            originals=p.server.hybrid_store.get_conv_messages(cid)
            old=copy.deepcopy(originals)
            for message in old:
                if message.get('role')=='assistant':
                    message['metadata']['responses_display']=[{'event':'hosted_tool','id':'tool-http','type':kind,'name':'x_keyword_search','status':'completed'}]
            read=p.server.hybrid_store.get_conv_messages
            monkeypatch.setattr(p.server.hybrid_store,'get_conv_messages',lambda target:old if target==cid else read(target))
            recovered=await client.post(path,json=body);assert recovered.status_code==200,recovered.text
            assert 'Fixture actual streamed query' in recovered.text and 'responses_history' not in recovered.text
            assert 'arguments' not in old[-1]['metadata']['responses_display'][0]
        assert len([v for v in p.calls if v[0]=='POST'])==1
    asyncio.run(exercise())

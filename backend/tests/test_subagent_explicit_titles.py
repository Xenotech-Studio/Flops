"""Real server entry rejects illegal title fields before launch or authorization."""
import asyncio
import json
from unittest.mock import AsyncMock
import pytest
from test_codex_steering import product, prepare_route
from test_cross_conversation_authorization_returns import env, UID, REQUESTER, TARGET, run_tool
from agent.tools.tool_routing import validate_subagent_title, _subagent_translate_to_executor


@pytest.mark.parametrize('kind',['claude','cursor','codex','flops'])
@pytest.mark.parametrize('args',[{}, {'title':''}, {'title':' \n'}, {'title':None}, {'title':33}])
def test_start_rejected_before_side_effects(product,monkeypatch,kind,args):
    server,r,user=product
    launch=AsyncMock();monkeypatch.setattr(server,'_send_run_tool_and_wait_stream',launch)
    spawn=AsyncMock();monkeypatch.setattr(server,'_spawn_flops_subagent',spawn)
    before=set(r.keys('*'))
    result=asyncio.run(server._execute_via_executor(None,function_name='subagent_start',
        arguments={'agent_type':kind,'track':'notify','prompt':'body',**args},
        tool_domains=['/tools/subagent'],user_id=user,conversation_id='test-parent'))
    assert result['error_code']=='invalid_arguments'
    assert result['delivery']['status']=='not_delivered'
    launch.assert_not_awaited();spawn.assert_not_awaited()
    assert set(r.keys('*'))==before


@pytest.mark.parametrize('kind',['claude','cursor','codex','flops'])
@pytest.mark.parametrize('extra',[{'title':'forbidden'},{'title':None},{'update_title':' \n'}, {'update_title':None}, {'prompt':'','update_title':'name'}])
def test_continue_forbidden_field_even_without_additionalproperties(product,monkeypatch,kind,extra):
    server,_,user=product
    launch=AsyncMock();monkeypatch.setattr(server,'_send_run_tool_and_wait_stream',launch)
    result=asyncio.run(server._execute_via_executor(None,function_name='subagent_continue',
        arguments={'agent_type':kind,'track':'none','session_id':'s','prompt':'body',**extra},
        tool_domains=['/tools/subagent'],user_id=user,conversation_id='test-parent'))
    assert result['error_code']=='invalid_arguments'
    launch.assert_not_awaited()


@pytest.mark.parametrize('kind',['claude','cursor','codex'])
@pytest.mark.parametrize('track',['sync','notify','none'])
def test_translate_preserves_full_title_separately(kind,track):
    title='简洁区分只是建议' * 100
    for op,field in [('subagent_start','title'),('subagent_continue','update_title')]:
        args={'agent_type':kind,'track':track,'prompt':'body',field:title,'session_id':'s'}
        assert validate_subagent_title(op,args) is None
        _,translated=_subagent_translate_to_executor(op,args)
        assert translated[field]==title and translated['prompt']=='body'
        assert translated.get('background',False)==(track!='sync')


def test_old_executor_cannot_claim_title_written(product,monkeypatch):
    server,r,user=product
    invoke=prepare_route(product,monkeypatch)
    key=f'local_executor:{user}:test-device';info=json.loads(r.get(key));info['capabilities'].remove('executor.subagent.title.v1');r.set(key,json.dumps(info))
    monkeypatch.setattr(server,'_list_online_local_executors',lambda _: [info])
    dispatch=AsyncMock();monkeypatch.setattr(server,'_send_run_tool_and_wait_stream',dispatch)
    result=asyncio.run(invoke(update_title='new name'))
    assert result['error_code']=='executor_upgrade_required' and result['delivery']['status']=='not_delivered'
    dispatch.assert_not_awaited()


def test_flops_continue_stores_title_without_changing_message(env,monkeypatch):
    import server
    env.conv(REQUESTER);env.conv(TARGET,title='Original')
    monkeypatch.setattr(server,'_resolve_kagent_for_target',lambda *a,**k:(None,'not_needed'))
    queue=[];monkeypatch.setattr(server,'push_send_queue_item',lambda *a:queue.append(a[-1]))
    monkeypatch.setattr(server,'_spawn_send_queue_drain_run',AsyncMock())
    for extra,title in [({},'Original'),({'update_title':'标题'*100},'标题'*100),({},'标题'*100)]:
        result=run_tool('subagent_continue',prompt='original body',track='none',session_id=TARGET,**extra)
        assert result['success'] and result['title']==title
        assert json.loads(env.get(f'conversation:{UID}:{TARGET}'))['title']==title
        assert queue[-1]['content']=='original body'
    assert len(queue)==3


def test_flops_rename_failure_does_not_send(env,monkeypatch):
    import server
    env.conv(REQUESTER);env.conv(TARGET,title='Original')
    monkeypatch.setattr(server,'_resolve_kagent_for_target',lambda *a,**k:(None,'not_needed'))
    monkeypatch.setattr(server,'patch_conversation_root_meta',lambda *a,**k:False)
    queue=[];monkeypatch.setattr(server,'push_send_queue_item',lambda *a:queue.append(a[-1]))
    result=run_tool('subagent_continue',prompt='body',track='none',session_id=TARGET,update_title='New')
    assert result['error_code']=='title_update_failed' and not queue


def test_schema_required_title_no_hard_length_limit():
    import jsonschema
    from agent.tools.tool_defs import LOCAL_EXECUTOR_TOOLS
    schemas={row['function']['name']:row['function']['parameters'] for row in LOCAL_EXECUTOR_TOOLS}
    base={'agent_type':'codex','track':'notify','prompt':'body'}
    with pytest.raises(jsonschema.ValidationError):jsonschema.validate(base,schemas['subagent_start'])
    jsonschema.validate({**base,'title':'任务'*500},schemas['subagent_start'])
    with pytest.raises(jsonschema.ValidationError):jsonschema.validate({**base,'session_id':'s','title':'not allowed'},schemas['subagent_continue'])
    jsonschema.validate({**base,'session_id':'s','update_title':'letters'*500},schemas['subagent_continue'])


def test_flops_real_start_persists_explicit_title_and_prevents_auto_title(product,monkeypatch):
    server,r,user=product
    from agent.conversation_system.title_agent import should_run_title_agent
    monkeypatch.setattr(server,'get_conversation_model',lambda *a,**k:'test-model')
    monkeypatch.setattr(server,'_spawn_send_queue_drain_run',AsyncMock())
    monkeypatch.setattr(server,'_stash_spawner_keys_for_subagent',lambda *a,**k:False)
    title='创建显式标题'*30
    result=asyncio.run(server._spawn_flops_subagent(user_id=user,prompt='separate body',title=title,
        track='none',spawner_conversation_id='test-parent'))
    assert result['success'] and result['title']==title
    meta=json.loads(r.get(f"conversation:{user}:{result['session_id']}"))
    assert meta['title']==title and meta['title_user_set']
    assert not should_run_title_agent(meta,[{'role':'user','content':'body'}])
    same=asyncio.run(server._spawn_flops_subagent(user_id=user,prompt='separate body',title=title,
        track='none',spawner_conversation_id='test-parent'))
    assert same['session_id']==result['session_id'] and same['title']==title


def test_flops_encrypted_rename_does_not_store_plain_title(env,monkeypatch):
    import server
    from test_cross_conversation_authorization_returns import KEY
    env.conv(REQUESTER);env.conv(TARGET,encrypted=True,title='Original')
    monkeypatch.setattr(server,'_get_encrypted_child_kconv',lambda *a:KEY)
    monkeypatch.setattr(server,'_resolve_kagent_for_target',lambda *a,**k:(None,'not_needed'))
    monkeypatch.setattr(server,'push_send_queue_item',lambda *a:None)
    monkeypatch.setattr(server,'_spawn_send_queue_drain_run',AsyncMock())
    result=run_tool('subagent_continue',prompt='body',track='none',session_id=TARGET,update_title='Secret title')
    assert result['title']=='Secret title' and result['success']
    raw=env.get(f'conversation:{UID}:{TARGET}')
    assert 'Secret title' not in raw
    assert json.loads(raw)['title_ciphertext']

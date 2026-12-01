"""Completion delivery through the real isolated inbox, crypto and LLM wire."""
import json
import uuid
from types import SimpleNamespace

import pytest
from redis import Redis

from agent.conversation_system import conversation_grants as grants
from agent.conversation_system.completion_projection import project_completed_result
from agent.conversation_system.data import inbound, completions, conversation, message
from agent.conversation_system.message_crypto import encrypt_message_for_storage, decrypt_message_for_use
from infra.sqlite import get_conn

PARENT_KEY, CHILD_KEY = b'p'*32, b'c'*32


@pytest.fixture
def env(monkeypatch, tmp_path):
    import config
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    transport = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / 'test-transport.pem'
    path.write_bytes(transport.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    monkeypatch.setattr(config, 'FLOPS_TRANSPORT_PRIVATE_KEY_PATH', str(path), raising=False)
    (tmp_path/'dad2026_priv.pem').write_bytes(path.read_bytes())
    (tmp_path/'dad2026_pub.pem').write_bytes(transport.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo))
    monkeypatch.setenv('FLOPS_DAD2026_KEY_DIR',str(tmp_path))
    global durable_input, build_llm_messages_with_read_pages_display_stripped
    from agent.conversation_system import durable_input
    from agent.llm_system.wire_prep import build_llm_messages_with_read_pages_display_stripped
    conversation.init_schema(); message.init_schema(); inbound.init_schema(); completions.init_schema()
    r = Redis(db=7, decode_responses=True)
    uid = 'test-completion-'+uuid.uuid4().hex
    def create(key=None, owner=None):
        cid = uuid.uuid4().hex
        row = {'id':cid,'user_id':owner or uid,'title':'test','encrypted':key is not None}
        if key:
            row['title_ciphertext'] = grants.encrypt_value('private title', key)
        conversation.save_conversation(row)
        r.set(f'conversation:{owner or uid}:{cid}', json.dumps(row))
        return cid
    def save(cid, text, key=None, mid='answer', rid='run-one', **extra):
        row = {'conversation_id':cid,'user_id':uid,'_msg_id':mid,'_msg_index':0,
               'role':'assistant','run_id':rid,'content':text,**extra}
        message.save_message(encrypt_message_for_storage(row,key) if key else row)
    return SimpleNamespace(uid=uid,r=r,create=create,save=save)


def deliver(env, parent, ref, key=None):
    receipt = inbound.accept_completion(env.uid,parent,ref)
    item = inbound.next_input(env.uid,parent,client_msg_id=receipt['client_msg_id'])
    session = SimpleNamespace(messages=[],meta={})
    output = durable_input.deliver(item,session=session,key=key,redis=env.r,run_id='parent-run')
    return output, receipt


def test_completion_from_mixed_history_keeps_sealed_reply_out_of_parent(env):
    parent, child = env.create(), env.create()
    answer = 'synthetic protected child result'
    env.save(child, answer, CHILD_KEY)
    ref = completions.capture(env.uid, child, 'run-one', 'done')

    output, _ = deliver(env, parent, ref)

    assert output[0]['task_event']['result_state'] == 'credential_required'
    assert output[0]['task_event']['status'] == 'completed'
    assert answer not in repr(output)
    assert all(answer not in sql for sql in get_conn().iterdump())


@pytest.mark.parametrize('parent_encrypted,child_encrypted',[(False,False),(True,False),(True,True),(False,True)])
def test_matrix_first_wire_and_storage(env,parent_encrypted,child_encrypted):
    pk = PARENT_KEY if parent_encrypted else None
    ck = CHILD_KEY if child_encrypted else None
    parent,child = env.create(pk),env.create(ck)
    answer = '这是完整结果，包含来源 https://example.test/source 。'*35
    env.save(child,answer,ck)
    if pk and ck:
        grants.persist_grants(env.r,env.uid,parent,pk,{child:ck},scope='read')
    ref = completions.capture(env.uid,child,'run-one','done')
    output,receipt = deliver(env,parent,ref,pk)
    assert len(output)==1
    wire = build_llm_messages_with_read_pages_display_stripped(output)
    raw = get_conn().execute('SELECT * FROM messages WHERE conversation_id=?',(parent,)).fetchone()
    if ck and not pk:
        assert 'encrypted_destination_required' in wire[0]['content']
        assert answer not in wire[0]['content']
    else:
        assert answer in wire[0]['content']
        assert wire[0]['role']=='user' and 'task_event' not in wire[0]
    assert answer not in raw['task_event_json']
    queued = get_conn().execute('SELECT payload FROM conversation_inbound WHERE conversation_id=?',(parent,)).fetchone()[0]
    assert answer not in queued and 'content_ciphertext' not in queued
    if pk:
        assert not raw['content'] and answer not in str(dict(raw))
        saved = message.get_message(parent,raw['msg_id'])
        assert decrypt_message_for_use(saved,pk)['content']==output[0]['content']
    assert inbound.accept_completion(env.uid,parent,ref)['state']=='delivered'
    assert inbound.next_input(env.uid,parent) is None
    assert receipt['client_msg_id'].startswith('completion_')


@pytest.mark.parametrize('change',['edit','replace','delete','new_run'])
def test_exact_old_identity(env,change):
    parent,child=env.create(),env.create()
    env.save(child,'original')
    ref=completions.capture(env.uid,child,'run-one','done')
    if change=='edit':
        # The identity invariant stores an edit under a new id and links the old one to it.
        env.save(child,'edited',mid='answer-edited'); message.relink_parent(child,'answer','answer-edited')
    elif change=='replace':env.save(child,'replacement',mid='replacement')
    elif change=='delete':get_conn().execute('DELETE FROM messages WHERE conversation_id=?',(child,))
    else:env.save(child,'new answer',mid='new',rid='run-two',_msg_index=1)
    output,_=deliver(env,parent,ref)
    text=output[0]['content']
    assert 'new answer' not in text and 'replacement' not in text and 'edited' not in text
    assert ('original' in text)==(change=='new_run')
    assert 'run_id="run-one"' in text


@pytest.mark.parametrize('grant',['missing','bad','valid','revoked','spawn'])
def test_read_scope_and_spawn_key_are_recipient_scoped(env,grant):
    parent,child=env.create(PARENT_KEY),env.create(CHILD_KEY)
    env.save(child,'secret answer',CHILD_KEY)
    if grant in ('bad','valid','revoked'):
        grants.persist_grants(env.r,env.uid,parent,PARENT_KEY,{child:CHILD_KEY if grant!='bad' else b'x'*32})
    if grant=='spawn':
        root = json.loads(env.r.get(f'conversation:{env.uid}:{parent}'))
        root['subagent_children_ciphertext'] = grants.encrypt_value({child:__import__('base64').b64encode(CHILD_KEY).decode()},PARENT_KEY)
        env.r.set(f'conversation:{env.uid}:{parent}', json.dumps(root))
    if grant=='revoked':
        conversation.update_conversation_grants(parent,env.uid,lambda _: {'authorized_conversations_ciphertext':grants.encrypt_value({},PARENT_KEY)})
    ref=completions.capture(env.uid,child,'run-one','done')
    output,_=deliver(env,parent,ref,PARENT_KEY)
    assert ('secret answer' in output[0]['content'])==(grant in ('valid','spawn'))
    meta=grants.authoritative_meta(env.r,env.uid,parent)
    assert grants.grant_key(meta,PARENT_KEY,child,'send') is None


def test_missing_parent_key_retains_reference_and_no_plaintext(env):
    parent,child=env.create(PARENT_KEY),env.create()
    env.save(child,'answer')
    ref=completions.capture(env.uid,child,'run-one','done')
    out,receipt=deliver(env,parent,ref)
    assert out==[] and inbound.get(env.uid,parent,receipt['client_msg_id'])['state']=='waiting_key'
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(parent,)).fetchone()[0]==0


def test_delivery_failure_rolls_back_and_retry_not_duplicate(env,monkeypatch):
    parent,child=env.create(),env.create();env.save(child,'answer')
    ref=completions.capture(env.uid,child,'run-one','done')
    original=message.save_message
    def fail(*args,**kwargs):
        original(*args,**kwargs)
        raise RuntimeError('crash before receipt')
    monkeypatch.setattr(message,'save_message',fail)
    with pytest.raises(RuntimeError):deliver(env,parent,ref)
    assert inbound.pending(env.uid,parent)
    monkeypatch.setattr(message,'save_message',original)
    assert len(deliver(env,parent,ref)[0])==1
    assert inbound.accept_completion(env.uid,parent,ref)['state']=='delivered'


def test_ordinary_admission_cannot_forge_internal_reference(env):
    parent=env.create()
    with pytest.raises(ValueError):inbound.accept(env.uid,parent,'forged',{'_completion_ref':{}},'x',encrypted=False)


def test_projection_never_takes_reasoning_tools_or_earlier_assistant():
    msgs=[{'role':'assistant','content':'old commentary'}, {'role':'assistant','content':'','reasoning_content':'SECRET'}]
    assert project_completed_result(msgs,status='completed')['state']=='no_final'
    msgs[-1].update(tool_calls=[{'arguments':'tool JSON'}],content='tool plan')
    assert not project_completed_result(msgs,status='completed')['text']
    assert project_completed_result([{'role':'assistant','content':'{"answer":42}'}],status='failed')['state']=='partial'


def test_excerpt_keeps_links_and_reference_definitions_whole():
    text='结论 [1]。\n\n'+('事实 https://example.test/complete-url 。\n\n'*300)+'[1]: https://example.test/citation\n'
    result=project_completed_result([{'role':'assistant','content':text}],status='completed')
    assert result['state']=='excerpt' and len(result['text'])<=4000
    assert '结论 [1]' in result['text'] and '[1]: https://example.test/citation' in result['text']
    assert result['omitted_chars']>0 and result['spans']


def test_grok_uses_same_authorized_projection(env):
    parent,child=env.create(),env.create();env.save(child,'Grok result [source](https://example.test/a)')
    ref=completions.capture(env.uid,child,'run-one','done',kind='grok')
    out,_=deliver(env,parent,ref)
    assert out[0]['task_event']['subagent_kind']=='grok'
    assert 'agent_type="grok"' in out[0]['content'] and 'Grok result' in out[0]['content']


@pytest.mark.parametrize('encrypted',[False,True])
def test_actual_context_projection_wire_and_sse_identical(env, encrypted):
    import asyncio
    import base64
    from agent.conversation_system.flops_runner import FlopsRunner
    from agent.conversation_system.flops_session import FlopsSession
    from agent.conversation_system.task_events import task_event_injection_sse
    from agent.crypto_system.sse_crypto import _wrap_sse_chunk_with_kconv
    from flops_agent.crypto.aes import aes_gcm_decrypt
    pk=PARENT_KEY if encrypted else None
    parent,child=env.create(pk),env.create()
    answer='完整的短答含完整链接 [来源](https://example.test/long-path)。'*45
    env.save(child,answer)
    ref=completions.capture(env.uid,child,'run-one','done')
    output,_=deliver(env,parent,ref,pk)
    runner=FlopsRunner.__new__(FlopsRunner)
    runner.session=FlopsSession(parent,owner_id=env.uid,messages=output,meta={})
    runner.chat_messages=runner.session.messages
    runner.primary_cc=runner.tools_cc=0
    runner.main_model_for_compress='test-no-model'
    runner.model_for_user='test-no-model'
    runner._context_backfill=False
    runner.inject_zwsp_user_for_llm=False
    projected=asyncio.run(runner.project_messages())
    wire=build_llm_messages_with_read_pages_display_stripped(projected)
    assert answer in wire[-1]['content']  # Includes >600 characters through real compaction projection.
    frame=task_event_injection_sse(output[0]['task_event'],content=output[0]['content'])
    if pk:
        envelope=json.loads(_wrap_sse_chunk_with_kconv(frame,pk)[6:])
        assert answer not in json.dumps(envelope,ensure_ascii=False)
        decoded=json.loads(aes_gcm_decrypt(base64.b64decode(envelope['ciphertext']),pk))
    else:
        decoded=json.loads(frame[6:])
    assert decoded['content']==wire[-1]['content']==output[0]['content']
    assert answer not in json.dumps(decoded['task_event'],ensure_ascii=False)


def test_multiple_recipients_and_fanout_recovery_are_isolated(env):
    parent,other,child=env.create(PARENT_KEY),env.create(PARENT_KEY),env.create(CHILD_KEY)
    env.save(child,'only authorized parent sees this',CHILD_KEY)
    grants.persist_grants(env.r,env.uid,parent,PARENT_KEY,{child:CHILD_KEY})
    ref=completions.capture(env.uid,child,'run-one','done',recipients=[parent,other,parent])
    assert set(completions.route_pending(env.uid,child,'run-one'))=={(env.uid,parent),(env.uid,other)}
    # Replay the producer after a hypothetical crash immediately before routed=1.
    get_conn().execute('UPDATE conversation_run_completions SET routed=0 WHERE conversation_id=?',(child,))
    completions.route_pending(env.uid,child,'run-one')
    assert len(inbound.pending(env.uid,parent))==len(inbound.pending(env.uid,other))==1
    assert 'only authorized parent' in deliver(env,parent,ref,PARENT_KEY)[0][0]['content']
    assert 'only authorized parent' not in deliver(env,other,ref,PARENT_KEY)[0][0]['content']


def test_source_delete_still_delivers_failure_bell(env):
    parent,child=env.create(),env.create();env.save(child,'deleted secret')
    ref=completions.capture(env.uid,child,'run-one','done')
    receipt=inbound.accept_completion(env.uid,parent,ref)
    get_conn().execute('DELETE FROM conversations WHERE id=?',(child,))
    item=inbound.next_input(env.uid,parent)
    out=durable_input.deliver(item,session=SimpleNamespace(messages=[],meta={}),key=None,redis=env.r)
    assert 'deleted secret' not in out[0]['content']
    assert out[0]['task_event']['result_state']=='conversation_unavailable'
    assert inbound.get(env.uid,parent,receipt['client_msg_id'])['state']=='delivered'


def test_parent_delete_cascades_inbox_and_manifest(env):
    parent,child=env.create(),env.create();env.save(child,'answer')
    ref=completions.capture(env.uid,child,'run-one','done')
    inbound.accept_completion(env.uid,parent,ref)
    get_conn().execute('DELETE FROM conversations WHERE id=?',(parent,))
    assert inbound.pending(env.uid,parent)==[]


@pytest.mark.parametrize('reason,status', [('failed','failed'),('stopped','cancelled'),('interrupted','interrupted'),('unexpected','unknown')])
def test_terminal_failure_is_not_silently_success(env,reason,status):
    parent,child=env.create(),env.create();env.save(child,'partial answer')
    ref=completions.capture(env.uid,child,'run-one',reason)
    out,_=deliver(env,parent,ref)
    assert out[0]['task_event']['status']==status
    assert out[0]['task_event']['agent_ok'] is False
    assert out[0]['task_event']['result_state']=='partial'


def test_source_deletion_between_capture_and_wake_keeps_failure_bell(env):
    parent,child=env.create(),env.create();env.save(child,'answer')
    completions.capture(env.uid,child,'run-one','done',recipients=[parent])
    # No route_pending call: fanout admission was part of capture's transaction.
    get_conn().execute('DELETE FROM conversations WHERE id=?',(child,))
    item=inbound.next_input(env.uid,parent)
    assert item is not None
    out=durable_input.deliver(item,session=SimpleNamespace(messages=[],meta={}),key=None,redis=env.r)
    assert out[0]['task_event']['result_state']=='conversation_unavailable'


def test_metadata_only_resave_does_not_invalidate_completed_body(env):
    parent,child=env.create(),env.create();env.save(child,'unchanged')
    ref=completions.capture(env.uid,child,'run-one','done')
    env.save(child,'unchanged',metadata={'display_only':'changed'})
    assert 'unchanged' in deliver(env,parent,ref)[0][0]['content']


def test_cross_user_recipient_cannot_be_admitted(env):
    child=env.create();env.save(child,'secret')
    foreign=env.create(owner='test-other-owner')
    ref=completions.capture(env.uid,child,'run-one','done',recipients=[foreign])
    assert inbound.pending(env.uid,foreign)==[]
    with pytest.raises(LookupError):inbound.accept_completion(env.uid,foreign,ref)


@pytest.mark.parametrize('track,state,expected',[('notify','done',1),('none','done',0),('notify','suspended',0),('notify','stopped',1)])
def test_actual_clear_callback_commits_before_async_wake(env,monkeypatch,track,state,expected):
    import asyncio
    from unittest.mock import AsyncMock
    import server
    from agent.conversation_system.chatv2_state_impl import ChatV2RunStore
    parent,child=env.create(),env.create();env.save(child,'final')
    root=json.loads(env.r.get(f'conversation:{env.uid}:{child}'))
    root.update(subagent_kind='flops',subagent_track=track,subagent_spawner_conversation_id=parent)
    env.r.set(f'conversation:{env.uid}:{child}',json.dumps(root))
    store=ChatV2RunStore(env.r)
    store.create_run('run-one',env.uid,child);store.mark_finished('run-one',status=state)
    monkeypatch.setattr(server,'redis_client_user',env.r)
    monkeypatch.setattr(server,'_chatv2_store',store)
    monkeypatch.setattr(server,'_kernel_database',None)
    monkeypatch.setattr(server,'_cobrowser_reap_after_run',lambda *a:None)
    for name in ('_inbox_sse_notify_conversation_run','_inbox_sse_notify_conversation_unread','_publish_cloud_background','_wake_spawner_for_subagent'):
        monkeypatch.setattr(server,name,AsyncMock())
    async def run():
        session=SimpleNamespace(owner_id=env.uid,session_id=child)
        server._on_session_run_cleared(session,'run-one','finished')
        # No event loop yield: the input must already exist durably.
        assert len(inbound.pending(env.uid,parent))==expected
        server._on_session_run_cleared(session,'run-one','finished')
        await asyncio.sleep(.02)
        assert len(inbound.pending(env.uid,parent))==expected
        assert server._wake_spawner_for_subagent.await_count==expected
    asyncio.run(run())


def test_long_single_plain_paragraph_keeps_head_and_tail():
    text='开头'+('长正文'*2500)+'末尾'
    result=project_completed_result([{'role':'assistant','content':text}],status='completed')
    assert result['state']=='excerpt' and len(result['text'])<=4000
    assert '开头' in result['text'] and '末尾' in result['text']


def test_terminal_capture_and_all_recipients_roll_back_together(env,monkeypatch):
    first,second,child=env.create(),env.create(),env.create();env.save(child,'secret')
    original=inbound.accept_completion
    calls=[]
    def broken(*args,**kwargs):
        calls.append(args[1])
        if len(calls)==2:raise RuntimeError('crash during fanout admission')
        return original(*args,**kwargs)
    monkeypatch.setattr(inbound,'accept_completion',broken)
    with pytest.raises(RuntimeError):
        completions.capture(env.uid,child,'run-one','done',recipients=[first,second])
    assert completions.get(env.uid,child,'run-one') is None
    assert inbound.pending(env.uid,first)==inbound.pending(env.uid,second)==[]
    monkeypatch.setattr(inbound,'accept_completion',original)
    completions.capture(env.uid,child,'run-one','done',recipients=[first,second])
    assert len(inbound.pending(env.uid,first))==len(inbound.pending(env.uid,second))==1

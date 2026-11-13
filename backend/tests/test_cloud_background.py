"""Accepted cloud delegation -> durable inbox projection -> terminal notification.
All Redis clients are redirected by root conftest; no user conversations are read.
"""
import asyncio
import json
from unittest.mock import AsyncMock
import pytest
from test_codex_steering import product
# Standalone targeted runs need an ephemeral transport key before importing server.
import config
import tempfile
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
_test_key = tempfile.NamedTemporaryFile(suffix='.pem')
_test_key.write(rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
_test_key.flush()
config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = _test_key.name
import os
from pathlib import Path
_test_keys = tempfile.TemporaryDirectory()
_private = serialization.load_pem_private_key(Path(_test_key.name).read_bytes(), password=None)
Path(_test_keys.name, 'dad2026_priv.pem').write_bytes(Path(_test_key.name).read_bytes())
Path(_test_keys.name, 'dad2026_pub.pem').write_bytes(_private.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
os.environ['FLOPS_DAD2026_KEY_DIR'] = _test_keys.name
from agent.conversation_system import cloud_background as cloud
from agent.conversation_system.store import get_subagent_session, add_conversation_subscription


def setup(product, monkeypatch):
    server, r, user = product
    for cid in ('parent', 'child', 'other'):
        r.set(f'conversation:{user}:{cid}', json.dumps({'title': cid}))
    monkeypatch.setattr(server, '_resolve_kagent_for_target', lambda *a, **k: (None, 'not_needed'))
    monkeypatch.setattr(server, '_spawn_send_queue_drain_run', AsyncMock())
    monkeypatch.setattr(server, 'push_send_queue_item', lambda *a: None)
    monkeypatch.setattr(server, 'send_queue_count', lambda *a: 0)
    monkeypatch.setattr(server, '_stash_spawner_keys_for_subagent', lambda *a, **k: False)
    monkeypatch.setattr(server, '_inbox_sse_broadcast_line', AsyncMock())
    return server, r, user


def test_wait_revision_identity_privacy_and_unsubscribe(product, monkeypatch):
    server, r, user = setup(product, monkeypatch)
    add_conversation_subscription(r, user, 'parent', 'child')
    assert cloud.waiting_projection(r, user) == {}  # permanent subscription isn't a task
    old = cloud.begin_wait(r, user, 'child', 'parent', 'notify')
    new = cloud.begin_wait(r, user, 'child', 'parent', 'notify')
    assert len(cloud.waiting_projection(r, user)['parent']) == 1
    assert not cloud.finish_wait(r, user, 'child', old, 'done')
    assert cloud.waiting_projection(r, user)['parent']['flops:child']['kind'] == 'flops_conversation'
    r.set(f'conversation:{user}:child', json.dumps({'title': 'private title', 'encrypted': True}))
    assert 'private title' not in json.dumps(cloud.waiting_projection(r, user))
    assert cloud.waiting_projection(r, user+'different') == {}
    assert cloud.finish_wait(r, user, 'child', new, 'failed')
    assert not cloud.finish_wait(r, user, 'child', new, 'done')
    assert cloud.waiting_projection(r, user) == {}
    cloud.begin_wait(r, user, 'child', 'parent', 'notify')
    cloud.cancel_wait(r, user, 'child', 'parent')
    assert cloud.waiting_projection(r, user) == {}


@pytest.mark.parametrize('reason', ['done', 'error'])
@pytest.mark.parametrize('native', [False, True])
def test_real_continue_track_finish_and_reconnect_projection(product, monkeypatch, reason, native):
    server, r, user = setup(product, monkeypatch)
    if native:
        r.set(f'conversation:{user}:child', json.dumps({'title':'child', 'subagent_kind':'flops',
            'subagent_spawner_conversation_id':'parent', 'subagent_track':'none'}))
    async def run():
        async def call(track, parent='parent'):
            return await server._execute_flops_subagent(function_name='subagent_continue',
                arguments={'agent_type':'flops','session_id':'child','prompt':'test delegation','track':track},
                user_id=user, conversation_id=parent)
        result = await call('notify')
        assert result.get('track') == 'notify', result
        # Durable projection is reconstructed from the same session record (refresh/reconnect).
        first = get_subagent_session(r,user,'child')['notification_revision']
        assert cloud.waiting_projection(r,user)['parent']['flops:child']['description'] == 'child'
        await call('none')
        if native:
            assert json.loads(r.get(f'conversation:{user}:child'))['subagent_track'] == 'none'
        assert cloud.waiting_projection(r,user) == {}
        await call('notify')
        await call('notify', 'other')
        assert set(cloud.waiting_projection(r,user)) == {'parent','other'}
        await server._conversation_run_finalize_notify(user,'child','old-run',reason,wait_revision=first)
        assert len(cloud.waiting_projection(r,user)) == 2
        # Simulate the real drain consuming the accepted queue, then run clearance.
        r.delete(f'send_queue:{user}:child')
        monkeypatch.setattr(server,'send_queue_count',lambda *a:0)
        revision = get_subagent_session(r,user,'child')['notification_revision']
        await server._conversation_run_finalize_notify(user,'child','run',reason,wait_revision=revision)
        assert cloud.waiting_projection(r,user) == {}
        count = r.llen(f'pending_task_events:{user}:parent')
        await server._conversation_run_finalize_notify(user,'child','run',reason,wait_revision=revision)
        assert r.llen(f'pending_task_events:{user}:parent') == count == 1
    asyncio.run(run())


def test_real_start_fast_completion_and_new_work_during_wake(product, monkeypatch):
    server, r, user = setup(product, monkeypatch)
    monkeypatch.setattr(server,'get_conversation_model',lambda *a,**k:'test-model')
    monkeypatch.setattr(server,'send_queue_count',lambda *a:0)
    async def fast(*args):
        await server._conversation_run_finalize_notify(user,args[1],'fast-run','done')
    monkeypatch.setattr(server,'_spawn_send_queue_drain_run',fast)
    async def run():
        result = await server._spawn_flops_subagent(user_id=user,prompt='body',title='Child title',
            track='notify',spawner_conversation_id='parent')
        await asyncio.sleep(0)
        child=result['session_id']
        assert cloud.waiting_projection(r,user) == {}
        assert r.llen(f'pending_task_events:{user}:parent') == 1
        # Dedupe start returns the same child, doesn't register another wait after completion.
        duplicate=await server._spawn_flops_subagent(user_id=user,prompt='body',title='Child title',
            track='notify',spawner_conversation_id='parent')
        assert duplicate['session_id']==child and cloud.waiting_projection(r,user)=={}
        cloud.begin_wait(r,user,child,'parent','notify')
        async def wake(*a,**kw):
            cloud.begin_wait(r,user,child,'parent','notify')
        monkeypatch.setattr(server,'_wake_spawner_for_subagent',wake)
        await server._conversation_run_finalize_notify(user,child,'second','done')
        assert len(cloud.waiting_projection(r,user)['parent'])==1
    asyncio.run(run())


def test_unauthorized_continue_never_registers_wait(product, monkeypatch):
    server, r, user = setup(product, monkeypatch)
    r.set(f'conversation:{user}:child', json.dumps({'encrypted': True, 'title':'cipher sentinel'}))
    monkeypatch.setattr(server, '_get_encrypted_child_kconv', lambda *a: None)
    monkeypatch.setattr(server, '_read_authorized_conversation_kconv', lambda *a: None)
    monkeypatch.setattr(server, '_emit_conv_access_request', lambda *a, **k: {'status':'needs_authorization'})
    result = asyncio.run(server._execute_flops_subagent(function_name='subagent_continue',
        arguments={'agent_type':'flops','session_id':'child','prompt':'private delegation','track':'notify'},
        user_id=user,conversation_id='parent'))
    assert result['status']=='needs_authorization'
    assert get_subagent_session(r,user,'child') is None
    assert cloud.waiting_projection(r,user)=={}


def test_inbox_reconnect_and_idle_subscription_not_permanent_task(product, monkeypatch):
    server, r, user = setup(product, monkeypatch)
    add_conversation_subscription(r,user,'parent','child')
    revision=cloud.begin_wait(r,user,'child','parent','notify')
    monkeypatch.setattr(server,'_inbox_snapshot_conv_pairs',lambda *a,**k:[('parent',{}),('child',{})])
    monkeypatch.setattr(server,'send_queue_count',lambda *a:1)
    async def snapshot():
        response=await server.conversations_inbox_stream(user_id=user)
        iterator=response.body_iterator
        first=await anext(iterator)
        await iterator.aclose()
        return json.loads(first.removeprefix('data: ').strip())
    first=asyncio.run(snapshot())
    assert first['cloud_tasks']['parent']['flops:child']['kind']=='flops_conversation'
    cloud.finish_wait(r,user,'child',revision,'failed')
    second=asyncio.run(snapshot())
    assert second['cloud_tasks']=={}
    assert second['cloud_revision']>first['cloud_revision']


def test_unsubscribe_one_parent_does_not_invalidate_other_waiters(product, monkeypatch):
    server, r, user = setup(product, monkeypatch)
    for parent in ('parent','other'):
        add_conversation_subscription(r,user,parent,'child')
        revision=cloud.begin_wait(r,user,'child',parent,'notify')
    cloud.cancel_wait(r,user,'child','parent')
    assert set(cloud.waiting_projection(r,user)) == {'other'}
    assert cloud.finish_wait(r,user,'child',revision,'done')
    assert cloud.waiting_projection(r,user)=={}


def test_projection_requires_actual_queued_or_live_work(product, monkeypatch):
    server, r, user = setup(product, monkeypatch)
    add_conversation_subscription(r,user,'parent','child')
    cloud.begin_wait(r,user,'child','parent','notify')
    assert server._cloud_background_projection(user)=={}
    monkeypatch.setattr(server,'send_queue_count',lambda *a:1)
    assert 'parent' in server._cloud_background_projection(user)
    monkeypatch.setattr(server,'send_queue_count',lambda *a:0)
    monkeypatch.setattr(server,'_chat_v2_run_is_live',lambda rid:rid=='live-run')
    r.set(f'conversation:{user}:child',json.dumps({'title':'child','active_chat_v2_run_id':'live-run'}))
    assert 'parent' in server._cloud_background_projection(user)
    r.set(f'conversation:{user}:child',json.dumps({'title':'child','active_chat_v2_run_id':'dead-run'}))
    assert server._cloud_background_projection(user)=={}


def test_existing_active_native_delegation_projection_without_backfill(product, monkeypatch):
    server, r, user = setup(product, monkeypatch)
    from agent.conversation_system.store import upsert_subagent_session
    r.set(f'conversation:{user}:child',json.dumps({'title':'child','subagent_track':'notify',
        'subagent_spawner_conversation_id':'parent','subagent_kind':'flops'}))
    upsert_subagent_session(r,user,'child',{'kind':'flops','status':'spawned','track':'notify'})
    monkeypatch.setattr(server,'send_queue_count',lambda *a:1)
    assert 'parent' in server._cloud_background_projection(user)
    assert 'notification_waits' not in get_subagent_session(r,user,'child')
    monkeypatch.setattr(server,'send_queue_count',lambda *a:0)
    asyncio.run(server._conversation_run_finalize_notify(user,'child','legacy-run','done'))
    assert get_subagent_session(r,user,'child')['status']=='done'
    event=json.loads(server._inbox_sse_broadcast_line.call_args.args[1].removeprefix('data: ').strip())
    assert event['cloud_tasks']=={}
    monkeypatch.setattr(server,'send_queue_count',lambda *a:1)
    upsert_subagent_session(r,user,'child',{'notification_waits':{}})
    assert server._cloud_background_projection(user)=={}

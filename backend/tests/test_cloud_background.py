"""Accepted cloud delegation -> durable inbox projection -> terminal notification.
All Redis clients are redirected by root conftest; no user conversations are read.
"""
import asyncio
import json
from unittest.mock import AsyncMock
import pytest
from test_codex_steering import product
from agent.conversation_system import cloud_background as cloud
from agent.conversation_system.data import inbound, conversation
from agent.conversation_system.store import get_subagent_session, add_conversation_subscription


def setup(product, monkeypatch):
    server, r, user = product
    for cid in ('parent', 'child', 'other'):
        conversation.save_conversation({'id':cid,'user_id':user,'title':cid})
        r.set(f'conversation:{user}:{cid}', json.dumps({'title': cid}))
    monkeypatch.setattr(server, '_resolve_kagent_for_target', lambda *a, **k: (None, 'not_needed'))
    monkeypatch.setattr(server, '_spawn_send_queue_drain_run', AsyncMock())
    monkeypatch.setattr(server, 'push_send_queue_item', lambda *a: None)
    monkeypatch.setattr(server, 'send_queue_count', lambda *a: 0)
    monkeypatch.setattr(inbound, 'pending_counts', lambda uid, cid: {'pending': server.send_queue_count(uid, cid)})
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
        count = len(inbound.pending(user,'parent'))
        await server._conversation_run_finalize_notify(user,'child','run',reason,wait_revision=revision)
        assert len(inbound.pending(user,'parent')) == count == 1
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
        assert len(inbound.pending(user,'parent')) == 1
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


def test_captured_completion_cannot_consume_new_wait_on_replay(product, monkeypatch):
    server, r, user = setup(product, monkeypatch)
    from agent.conversation_system.data import completions
    add_conversation_subscription(r, user, 'parent', 'child')
    old = cloud.begin_wait(r, user, 'child', 'parent', 'notify')
    server._capture_cloud_completion(user, 'child', 'old-run', 'done')
    assert completions.get(user, 'child', 'old-run')['wait_revision'] == old
    new = cloud.begin_wait(r, user, 'child', 'parent', 'notify')
    # A delayed callback/restart must use the captured version without a caller hint.
    asyncio.run(server._conversation_run_finalize_notify(user, 'child', 'old-run', 'done'))
    assert get_subagent_session(r, user, 'child')['notification_revision'] == new
    assert 'parent' in cloud.waiting_projection(r, user)
    asyncio.run(server._conversation_run_finalize_notify(user, 'child', 'new-run', 'done'))
    assert cloud.waiting_projection(r, user) == {}
    assert len(inbound.pending(user, 'parent')) == 2
    asyncio.run(server._conversation_run_finalize_notify(user, 'child', 'old-run', 'done'))
    assert len(inbound.pending(user, 'parent')) == 2


def test_legacy_completion_without_revision_cannot_consume_new_wait(product, monkeypatch):
    server, r, user = setup(product, monkeypatch)
    from agent.conversation_system.data import completions
    add_conversation_subscription(r, user, 'parent', 'child')
    # A completion persisted before revision binding is safe to replay: it may
    # deliver its durable bell, but it cannot claim a newer delegation's wait.
    completions.capture(user, 'child', 'legacy-run', 'done', recipients=['parent'])
    current = cloud.begin_wait(r, user, 'child', 'parent', 'notify')
    asyncio.run(server._conversation_run_finalize_notify(user, 'child', 'legacy-run', 'done'))
    assert get_subagent_session(r, user, 'child')['notification_revision'] == current
    assert 'parent' in cloud.waiting_projection(r, user)


def test_notification_route_failure_keeps_recoverable_identity(product, monkeypatch):
    server, r, user = setup(product, monkeypatch)
    from agent.conversation_system.data import completions
    add_conversation_subscription(r, user, 'parent', 'child')
    old = cloud.begin_wait(r, user, 'child', 'parent', 'notify')
    route = completions.route_pending
    monkeypatch.setattr(completions, 'route_pending', lambda *a: (_ for _ in ()).throw(RuntimeError('offline')))
    with pytest.raises(RuntimeError, match='offline'):
        asyncio.run(server._conversation_run_finalize_notify(user, 'child', 'run', 'done'))
    assert completions.get(user, 'child', 'run')['wait_revision'] == old
    assert len(inbound.pending(user, 'parent')) == 1
    # An unnotified but idle target is not running. Keep its durable record intact.
    assert server._cloud_background_projection(user) == {}
    assert get_subagent_session(r, user, 'child')['notification_waits']
    monkeypatch.setattr(completions, 'route_pending', route)
    asyncio.run(server._conversation_run_finalize_notify(user, 'child', 'run', 'done'))
    assert cloud.waiting_projection(r, user) == {}
    assert len(inbound.pending(user, 'parent')) == 1


@pytest.mark.parametrize('initially_waiting', [False, True])
@pytest.mark.parametrize('busy_stream', [False, True])
def test_live_inbox_reconciles_lost_broadcast_without_reaping(product, monkeypatch, initially_waiting, busy_stream):
    server, r, user = setup(product, monkeypatch)
    add_conversation_subscription(r, user, 'parent', 'child')
    if initially_waiting:
        cloud.begin_wait(r, user, 'child', 'parent', 'notify')
    monkeypatch.setattr(server, '_INBOX_CLOUD_RECONCILE_SECONDS', .01)
    monkeypatch.setattr(server, '_inbox_snapshot_conv_pairs', lambda *a, **k: [('parent', {}), ('child', {})])
    monkeypatch.setattr(server, 'send_queue_count', lambda uid, cid: 1 if cid == 'child' else 0)
    async def run():
        response = await server.conversations_inbox_stream(user_id=user)
        stream = response.body_iterator
        first = json.loads((await anext(stream))[6:])
        assert bool(first['cloud_tasks']) == initially_waiting
        await anext(stream)  # pins
        cloud.begin_wait(r, user, 'child', 'parent', 'notify')
        # Client sees a start after an empty snapshot, then misses the terminal broadcast.
        # The periodic snapshot must still send an empty replacement.
        monkeypatch.setattr(server, 'send_queue_count', lambda uid, cid: 0)
        cloud.begin_wait(r, user, 'other', 'parent', 'notify')
        add_conversation_subscription(r, user, 'parent', 'other')
        monkeypatch.setattr(server, '_chat_v2_run_is_live', lambda rid: rid == 'live')
        r.set(f'conversation:{user}:other', json.dumps({'active_chat_v2_run_id': 'live'}))
        if busy_stream:
            q = next(iter(server._inbox_sse_subscribers[user]))
            for _ in range(100):
                q.put_nowait('data: {"type":"unrelated"}\n\n')
        for _ in range(150):
            frame = await asyncio.wait_for(anext(stream), 1)
            if frame.startswith('data: '):
                event = json.loads(frame[6:])
                if event['type'] == 'cloud_background':
                    assert set(event['cloud_tasks']['parent']) == {'flops:other'}
                    assert event['cloud_revision'] > first['cloud_revision']
                    break
            await asyncio.sleep(.001)
        else:
            pytest.fail('live stream never reconciled its cloud projection')
        await stream.aclose()
        # Projection repair is read-only, not a fabricated completion or registry purge.
        assert get_subagent_session(r, user, 'child')['status'] == 'spawned'
        assert get_subagent_session(r, user, 'child')['notification_waits']
        assert get_subagent_session(r, user, 'other')['status'] == 'spawned'
    asyncio.run(run())


def test_projection_keeps_stale_index_and_targets_legacy_wait(product, monkeypatch):
    server, r, user = setup(product, monkeypatch)
    from agent.conversation_system.store import subagent_sessions_index_key, upsert_subagent_session

    index = subagent_sessions_index_key(user)
    r.sadd(index, 'missing')
    upsert_subagent_session(r, user, 'child', {'kind': 'flops', 'status': 'running', 'track': 'notify'})
    r.set(f'conversation:{user}:child', json.dumps({
        'subagent_spawner_conversation_id': 'parent', 'subagent_track': 'notify',
    }))
    monkeypatch.setattr(server, 'send_queue_count', lambda uid, cid: 1)
    assert not server._cloud_background_projection(user, first_match_for='other')
    assert server._cloud_background_projection(user, first_match_for='parent') == server._cloud_background_projection(user)
    assert r.sismember(index, 'missing')


def test_concurrent_publications_keep_recipient_order(product, monkeypatch):
    from threading import Event

    server, _, user = setup(product, monkeypatch)
    entered, release = Event(), Event()
    calls = []

    def project(uid):
        calls.append(uid)
        if len(calls) == 1:
            entered.set()
            assert release.wait(3)
            return {'first': {}}
        return {'second': {}}

    monkeypatch.setattr(server, '_cloud_background_projection', project)

    async def run():
        first = asyncio.create_task(server._publish_cloud_background(user))
        assert await asyncio.to_thread(entered.wait, 3)
        second = asyncio.create_task(server._publish_cloud_background(user))
        try:
            await asyncio.sleep(0)
            assert server._inbox_sse_broadcast_line.await_count == 0
        finally:
            release.set()
        await asyncio.gather(first, second)
        sent = [json.loads(call.args[1][6:]) for call in server._inbox_sse_broadcast_line.await_args_list]
        assert [list(event['cloud_tasks']) for event in sent] == [['first'], ['second']]
        assert sent[0]['cloud_revision'] < sent[1]['cloud_revision']

    asyncio.run(run())

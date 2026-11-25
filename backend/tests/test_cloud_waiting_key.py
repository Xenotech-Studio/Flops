"""Read-only locked-work projections; fixtures use isolated SQLite and Redis."""
import asyncio
import json

import pytest
from test_codex_steering import product
from agent.conversation_system import cloud_background as cloud
from agent.conversation_system.data import conversation, inbound, completions
from agent.conversation_system.store import add_conversation_subscription, get_subagent_session, upsert_subagent_session


@pytest.mark.parametrize('legacy', [False, True])
def test_locked_targets_lifecycle_privacy_and_precedence(product, monkeypatch, legacy):
    server, r, user = product
    for cid in ('parent', 'other', 'a', 'b', 'c', 'foreign'):
        conversation.save_conversation({'id': cid, 'user_id': user, 'title': 'fixture'})
        r.set(f'conversation:{user}:{cid}', json.dumps({'title': 'cipher sentinel', 'encrypted': True}))
    for cid, count in (('a', 2), ('b', 2), ('c', 1)):
        for parent in ('parent', 'other'):
            add_conversation_subscription(r, user, parent, cid)
            cloud.begin_wait(r, user, cid, parent, 'notify')
        if legacy:
            upsert_subagent_session(r, user, cid, {'notification_revision': ''})
        completions.capture(user, cid, 'old-run', 'done', recipients=['parent'])
        for n in range(count):
            inbound.accept(user, cid, str(n), {'content_ciphertext': 'cipher sentinel'}, str(n), encrypted=True)
        inbound.waiting_for_key(user, cid, 'private key error sentinel')
    # An unrelated agent/session must never enter the Flops/Grok projection.
    upsert_subagent_session(r, user, 'foreign', {'kind': 'codex', 'status': 'running', 'track': 'notify'})
    before = {cid: inbound.pending(user, cid) for cid in ('a', 'b', 'c')}
    records = {cid: get_subagent_session(r, user, cid) for cid in before}
    monkeypatch.setattr(server, '_chat_v2_run_is_live', lambda rid: rid == 'live')
    projection = server._cloud_background_projection(user)
    assert set(projection) == {'parent', 'other'}
    assert len(projection['parent']) == 3
    assert [t['waiting_key_count'] for t in sorted(projection['parent'].values(), key=lambda t: t['conversationId'])] == [2, 2, 1]
    assert {t['status'] for t in projection['parent'].values()} == {'waiting_key'}
    assert 'sentinel' not in json.dumps(projection)
    assert server._cloud_background_projection(user + '-other') == {}
    assert inbound.pending_counts(user + '-other', 'a') == {}
    # Repeated polling/reconnect is strictly observational, including legacy completions.
    assert server._cloud_background_projection(user) == projection
    assert {cid: inbound.pending(user, cid) for cid in before} == before
    assert {cid: get_subagent_session(r, user, cid) for cid in before} == records
    assert completions.get(user, 'a', 'old-run')['wait_revision'] == ''
    r.set(f'conversation:{user}:a', json.dumps({'active_chat_v2_run_id': 'live'}))
    assert server._cloud_background_projection(user)['parent']['flops:a']['status'] == 'running'
    r.set(f'conversation:{user}:a', json.dumps({'active_chat_v2_run_id': 'dead'}))
    inbound.accept(user, 'a', 'ready', {'content': 'fixture'}, 'ready', encrypted=False)
    assert server._cloud_background_projection(user)['parent']['flops:a']['status'] == 'queued'
    # Another authorized waiter survives cancellation of this parent's wait.
    cloud.cancel_wait(r, user, 'b', 'parent')
    assert 'flops:b' not in server._cloud_background_projection(user)['parent']
    assert 'flops:b' in server._cloud_background_projection(user)['other']
    # Deleted target cannot be projected by a stale session record.
    r.delete(f'conversation:{user}:c')
    assert 'flops:c' not in server._cloud_background_projection(user)['parent']


def test_reconnect_and_periodic_unlock_transition_without_drain(product, monkeypatch):
    server, r, user = product
    for cid in ('parent', 'child'):
        conversation.save_conversation({'id': cid, 'user_id': user, 'title': cid})
        r.set(f'conversation:{user}:{cid}', json.dumps({'title': cid}))
    add_conversation_subscription(r, user, 'parent', 'child')
    revision = cloud.begin_wait(r, user, 'child', 'parent', 'notify')
    inbound.accept(user, 'child', 'locked', {'content': 'fixture'}, 'locked', encrypted=False)
    inbound.waiting_for_key(user, 'child', 'key unavailable')
    monkeypatch.setattr(server, '_INBOX_CLOUD_RECONCILE_SECONDS', .001)
    monkeypatch.setattr(server, '_inbox_snapshot_conv_pairs', lambda *a, **k: [('parent', {}), ('child', {})])
    monkeypatch.setattr(server, '_chat_v2_run_is_live', lambda rid: rid == 'live')
    async def run():
        stream = (await server.conversations_inbox_stream(user_id=user)).body_iterator
        first = json.loads((await anext(stream))[6:])
        assert first['cloud_tasks']['parent']['flops:child']['status'] == 'waiting_key'
        await anext(stream)  # pins
        # Simulate authorized client's run becoming live; projection must not wake it.
        r.set(f'conversation:{user}:child', json.dumps({'active_chat_v2_run_id': 'live'}))
        while True:
            frame = await asyncio.wait_for(anext(stream), 1)
            if frame.startswith('data: '):
                event = json.loads(frame[6:])
                if event['type'] == 'cloud_background':
                    break
        assert event['cloud_tasks']['parent']['flops:child']['status'] == 'running'
        assert event['cloud_revision'] > first['cloud_revision']
        assert not cloud.finish_wait(r, user, 'child', 'old-revision', 'done')
        assert inbound.get(user, 'child', 'locked')['state'] == 'waiting_key'
        assert get_subagent_session(r, user, 'child')['notification_revision'] == revision
        await stream.aclose()
    asyncio.run(run())

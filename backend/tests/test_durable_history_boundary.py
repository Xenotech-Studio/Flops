"""Sparse canonical history, lease recovery and encrypted input isolation."""
import asyncio
import json
import time
import uuid
from types import SimpleNamespace

import pytest
import redis

from agent.conversation_system import durable_input, flops_runner
from agent.conversation_system.data import conversation, inbound, message
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.message_crypto import encrypt_message_for_storage
from infra.sqlite import get_conn


@pytest.fixture
def env(request):
    uid, cid = 'test-boundary', 'test-boundary-' + uuid.uuid4().hex
    conversation.save_conversation({'id': cid, 'user_id': uid, 'title': 'fixture'})
    r = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket, decode_responses=True)
    r.set(f'conversation:{uid}:{cid}', json.dumps({'id': cid, 'user_id': uid}))
    return uid, cid, r


def history(env, shape, key=None):
    uid, cid, _ = env
    rows = []
    for i, extra in shape:
        row = {'_msg_id': f'{cid}-{i}', '_msg_index': i, 'user_id': uid,
               'conversation_id': cid, 'role': 'user', 'content': f'fixture {i}', **extra}
        message.save_message(encrypt_message_for_storage(row, key) if key else row)
        if extra.get('is_canonical', 1):
            rows.append(row)
    return rows


def accept(env, mid='new', key=None):
    return durable_input.receive(*env[:2], mid, {'role': 'user', 'content': 'new input'}, key)


def runner(env, messages, key=None):
    return SimpleNamespace(user_id=env[0], conversation_id=env[1], chat_run_id='test-run',
                           session=SimpleNamespace(messages=messages, meta={}), keys={'k_conv': key})


@pytest.mark.parametrize('key', [None, b'k'*32])
@pytest.mark.parametrize('shape', [
    [(0, {}), (2, {'role': 'assistant'})],
    [(0, {}), (1, {'is_canonical': 0}), (2, {'arrival': 'injection'})],
    [(0, {'arrival': 'trigger'}), (2, {'isMeta': True, 'kind': 'task_event'})],
    [(3, {}), (6, {'isMeta': True})],
    [],
])
def test_sparse_history_identity_and_count(env, shape, key):
    rows = history(env, shape, key)
    accept(env, key=key)
    item = inbound.claim(*env[:2])
    added = durable_input.deliver(item, session=SimpleNamespace(messages=rows, meta={}), key=key, redis=env[2])
    assert added[0]['_msg_index'] == (rows[-1]['_msg_index']+1 if rows else 0)
    assert message.canonical_message_ids(env[1], owner_id=env[0]) == [r['_msg_id'] for r in rows + added]
    assert get_conn().execute('SELECT message_count FROM conversations WHERE id=?', (env[1],)).fetchone()[0] == len(rows)+1


@pytest.mark.parametrize('change', ['missing', 'same-length-other-id', 'extra-meta', 'reorder'])
def test_real_stale_history_is_rejected_atomically(env, change):
    rows = history(env, [(0, {}), (2, {'role': 'assistant'})])
    stale = [dict(r) for r in rows]
    if change == 'missing': stale.pop()
    if change == 'same-length-other-id': stale[-1]['_msg_id'] = 'old-branch'
    if change == 'extra-meta': stale.append({'role': 'user', 'isMeta': True})
    if change == 'reorder': stale.reverse()
    accept(env)
    with pytest.raises(inbound.Conflict, match='history changed'):
        durable_input.deliver(inbound.claim(*env[:2]), session=SimpleNamespace(messages=stale, meta={}), key=None, redis=env[2])
    assert message.count_canonical_messages(env[1]) == 2
    assert inbound.get(*env[:2], 'new')['message_id'] is None


def test_append_replace_truncate_preserve_physical_positions(env):
    rows = history(env, [(0, {}), (2, {'role': 'assistant'}), (3, {'role': 'assistant'})])
    db = FlopsDatabase(env[2])
    db.replace_message(env[1], 1, {**rows[1], 'content': 'edited'}, owner_id=env[0])
    assert message.canonical_message_positions(env[1], owner_id=env[0]) == [(r['_msg_id'], r['_msg_index']) for r in rows]
    db.append_messages(env[1], [{'role': 'assistant', 'content': 'next'}], owner_id=env[0])
    positions = message.canonical_message_positions(env[1], owner_id=env[0])
    assert [p[1] for p in positions] == [0, 2, 3, 4]
    db.truncate_messages(env[1], keep=2, owner_id=env[0])
    assert message.canonical_message_ids(env[1], owner_id=env[0]) == [r['_msg_id'] for r in rows[:2]]
    accept(env)
    result = durable_input.deliver(inbound.claim(*env[:2]), session=SimpleNamespace(messages=rows[:2], meta={}), key=None, redis=env[2])
    assert result[0]['_msg_index'] == 3
    assert message.count_canonical_messages(env[1]) == 3


def test_sweep_recovers_expired_without_key_or_claim_and_fences_old(env):
    accept(env)
    old = inbound.claim(*env[:2], seconds=.01)
    time.sleep(.02)
    assert env[:2] in inbound.ready_conversations()
    assert inbound.get(*env[:2], 'new')['state'] == 'pending'
    assert inbound.recover_expired(user_id=env[0], conversation_id=env[1]) == 0
    with pytest.raises(inbound.Conflict): inbound.deliver(old, lambda *_: pytest.fail('old consumer wrote'))
    new = inbound.claim(*env[:2])
    assert new['version'] > old['version']
    assert inbound.recover_expired(now=time.time()) == 0
    durable_input.deliver(new, session=SimpleNamespace(messages=[], meta={}), key=None, redis=env[2])


def test_failed_delivery_releases_before_lifecycle_registration(env, monkeypatch):
    rows = history(env, [(0, {})])
    accept(env)
    monkeypatch.setattr(flops_runner.redis_clients, 'redis_client_user', env[2])
    r = runner(env, [])
    with pytest.raises(inbound.Conflict): flops_runner.FlopsRunner._claim_durable_input(r)
    assert inbound.get(*env[:2], 'new')['state'] == 'pending'
    assert inbound.ready_to_claim(*env[:2])
    assert not hasattr(r, '_inbound_claims')


def test_waiting_key_does_not_block_readable_input_and_can_resume(env, monkeypatch):
    accept(env, 'needs-other-key', b'x'*32)
    accept(env, 'readable', b'k'*32)
    monkeypatch.setattr(flops_runner.redis_clients, 'redis_client_user', env[2])
    async def run():
        r = runner(env, [], b'k'*32)
        added = flops_runner.FlopsRunner._claim_durable_input(r)
        assert added[0]['metadata']['client_msg_id'] == 'readable'
        assert inbound.get(*env[:2], 'needs-other-key')['state'] == 'waiting_key'
        r._inbound_heartbeat.cancel()
        inbound.release(r._inbound_claims[0], state='completed')
        r2 = runner(env, added, b'x'*32)
        resumed = flops_runner.FlopsRunner._claim_durable_input(r2)
        assert resumed[0]['metadata']['client_msg_id'] == 'needs-other-key'
        r2._inbound_heartbeat.cancel()
        inbound.release(r2._inbound_claims[0], state='completed')
    asyncio.run(run())


def test_attachment_and_reference_companions_are_persisted_and_counted(env):
    payload = {'role': 'user', 'content': 'attached', 'metadata': {
        'flops_attachments': [{'url': '/fixture.png', 'name': 'fixture.png', 'mime_type': 'image/png'}],
        'flops_refs': [{'type': 'message', 'text': 'quoted', 'message_id': 'fixture'}]}}
    durable_input.receive(*env[:2], 'attachments', payload, None)
    added = durable_input.deliver(inbound.claim(*env[:2]), session=SimpleNamespace(messages=[], meta={}), key=None, redis=env[2])
    assert len(added) >= 2
    assert any(row.get('isMeta') for row in added[1:])
    accept(env)
    next_rows = durable_input.deliver(inbound.claim(*env[:2], owner='next', client_msg_id='new', now=time.time()+130), session=SimpleNamespace(messages=added, meta={}), key=None, redis=env[2])
    assert next_rows[0]['_msg_index'] == len(added)


def test_delivered_claim_recovery_keeps_message_and_receipt(env):
    accept(env)
    item = inbound.claim(*env[:2])
    added = durable_input.deliver(item, session=SimpleNamespace(messages=[], meta={}), key=None, redis=env[2])
    assert inbound.recover_expired(user_id=env[0], conversation_id=env[1]) == 0
    get_conn().execute('UPDATE conversation_delivery_lease SET lease_until=0 WHERE user_id=? AND conversation_id=?', env[:2])
    get_conn().execute('UPDATE conversation_inbound SET lease_until=0 WHERE user_id=? AND conversation_id=?', env[:2])
    assert inbound.recover_expired(user_id=env[0], conversation_id=env[1]) == 1
    reclaimed = inbound.claim(*env[:2])
    assert reclaimed['message_id'] == added[0]['_msg_id']
    assert durable_input.deliver(reclaimed, session=SimpleNamespace(messages=added, meta={}), key=None, redis=env[2]) == []
    assert message.count_canonical_messages(env[1]) == 1


def test_all_unreadable_inputs_wait_without_busy_loop(env, monkeypatch):
    accept(env, 'one', b'x'*32)
    accept(env, 'two', b'y'*32)
    monkeypatch.setattr(flops_runner.redis_clients, 'redis_client_user', env[2])
    assert flops_runner.FlopsRunner._claim_durable_input(runner(env, [], b'k'*32)) == []
    assert [r['state'] for r in inbound.pending(*env[:2])] == ['waiting_key', 'waiting_key']
    assert inbound.ready_to_claim(*env[:2])


def test_recovery_cli_dry_run_backup_and_idempotency(env, tmp_path):
    import os
    from pathlib import Path
    import sqlite3
    import subprocess
    from infra import sqlite as sql
    accept(env)
    inbound.claim(*env[:2], seconds=.01)
    time.sleep(.02)
    copy = tmp_path/'recovery-copy.sqlite'
    with sqlite3.connect(copy) as target: sql.get_conn().backup(target)
    command = ['python', 'backend/agent/conversation_system/recover_inbound.py',
               '--database', str(copy), '--user', env[0], '--conversation', env[1]]
    proc_env = {**os.environ, 'PYTHONPATH':str(Path.cwd()/'backend')}
    result = subprocess.run(command, env=proc_env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    with sqlite3.connect(copy) as conn:
        assert conn.execute('SELECT state FROM conversation_inbound WHERE conversation_id=?', (env[1],)).fetchone()[0] == 'processing'
    for n in (1, 2):
        result = subprocess.run(command+['--apply','--backup',str(tmp_path/f'backup-{n}.sqlite')], env=proc_env,capture_output=True,text=True)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout.splitlines()[-1])['released_expired_claims'] == (1 if n==1 else 0)
    with sqlite3.connect(copy) as conn:
        assert conn.execute('SELECT state FROM conversation_inbound WHERE conversation_id=?', (env[1],)).fetchone()[0] == 'pending'


def test_legacy_append_and_prefix_trim_keep_sparse_prefix(env):
    from agent.conversation_system import store
    rows = history(env, [(0, {}), (3, {'role':'assistant'})])
    incoming = rows + [{'role':'assistant','content':'next'}]
    assert store._append_messages_incremental(env[2], *env[:2], incoming)
    assert [p[1] for p in message.canonical_message_positions(env[1], owner_id=env[0])] == [0,3,4]
    assert env[2].lrange(f'conversation:{env[0]}:{env[1]}:message_order',0,-1) == [r['_msg_id'] for r in incoming]
    changed = incoming[:2] + [{**incoming[2], 'content':'edited'}]
    assert store._write_messages_prefix_trim(env[2], *env[:2], changed, unchanged_prefix_len=2)
    assert [p[1] for p in message.canonical_message_positions(env[1], owner_id=env[0])] == [0,3,4]

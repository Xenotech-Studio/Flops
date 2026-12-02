"""Sparse canonical history, crash-safe delivery and encrypted input isolation."""
import json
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
        durable_input.deliver(inbound.next_input(*env[:2]), session=SimpleNamespace(messages=stale, meta={}), key=None, redis=env[2])
    assert message.count_canonical_messages(env[1]) == 2
    assert inbound.get(*env[:2], 'new')['message_id'] is None


def test_failed_delivery_leaves_input_pending_for_the_next_run(env, monkeypatch):
    history(env, [(0, {})])
    accept(env)
    monkeypatch.setattr(flops_runner.redis_clients, 'redis_client_user', env[2])
    r = runner(env, [])
    with pytest.raises(inbound.Conflict): flops_runner.FlopsRunner._deliver_durable_input(r)
    assert inbound.get(*env[:2], 'new')['state'] == 'pending'
    assert env[:2] in inbound.ready_conversations()



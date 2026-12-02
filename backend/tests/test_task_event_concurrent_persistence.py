"""Real isolated SQLite/Redis regressions for completion cards racing stale runs."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
import redis

from infra import redis_clients
from infra.sqlite import get_conn
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system import store
from agent.conversation_system.data import message as message_data
from agent.conversation_system.task_events import poll_task_events
from agent.tools.subagent.data import record_codex_receipt
from flops_agent.seams.database import sync_session


@pytest.fixture
def env(monkeypatch):
    r = redis.Redis()
    monkeypatch.setattr(redis_clients, 'redis_client_user', r)
    db = FlopsDatabase(r)
    uid, cid = 'test-notice-owner', 'test-notice-' + uuid4().hex
    db.create_session(cid, owner_id=uid, meta={'encrypted': True})
    keys = {'k_conv': b'n' * 32}
    db.append_messages(cid, [{'role': 'user', 'content': 'synthetic question'}], owner_id=uid, keys=keys)
    return r, db, uid, cid, keys


def receipt(env, turn='turn-1', task='start-1'):
    r, _, uid, cid, _ = env
    return record_codex_receipt(r, uid, 'test-device', cid, {
        'session_id': 'test-native-session', 'turn_id': turn, 'task_id': task,
        'subagent_track': 'notify', 'execution_status': 'completed',
        'turn_sequence': int(turn.rsplit('-', 1)[-1]), 'result_text': 'synthetic completion',
    }, finished=True)


def publish(env):
    r, db, uid, cid, keys = env
    messages = poll_task_events(uid, cid, arrival='trigger')
    db.append_messages(cid, messages, owner_id=uid, keys=keys)
    return messages


def old_view(env):
    _, db, uid, cid, keys = env
    return FlopsSession(cid, owner_id=uid, messages=db.load_messages(cid, owner_id=uid, keys=keys))


def rows(env):
    return message_data.list_conv_messages(env[3], page_size=100)


    # Exact pre-fix identity scheme + equal-count sync loses the canonical card.


def test_concurrent_publish_and_append_allocate_distinct_positions(env):
    _, db, uid, cid, keys = env
    receipt(env)
    def write(i):
        if i % 2:
            publish(env)
        else:
            db.append_messages(cid, [{'role': 'assistant', 'content': f'answer {i}'}], owner_id=uid, keys=keys)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(write, range(12)))
    result = rows(env)
    assert len(result) == 8
    assert len({m['_msg_index'] for m in result}) == 8
    assert sum(m.get('kind') == 'task_event' for m in result) == 1


def test_unknown_ordinary_writer_is_not_silently_truncated(env):
    _, db, uid, cid, keys = env
    session = old_view(env)
    db.append_messages(cid, [{'role': 'user', 'content': 'another input'}], owner_id=uid, keys=keys)
    session.messages.append({'role': 'assistant', 'content': 'old answer'})
    with pytest.raises(ValueError, match='concurrent history'):
        sync_session(db, session, keys=keys)
    assert len(rows(env)) == 2


@pytest.mark.parametrize('role,extra', [('user', {}), ('assistant', {}), ('user', {'isMeta': True, 'kind': 'task_event'})])
def test_missing_key_full_save_cannot_leak_plaintext_to_sqlite_or_redis(env, role, extra):
    r, _, uid, cid, _ = env
    before_sql = tuple(get_conn().execute('SELECT * FROM conversations WHERE id=?', (cid,)).fetchone())
    before_redis = {k: r.dump(k) for k in r.scan_iter()}
    with pytest.raises(ValueError, match='K_conv'):
        store.save_merged_conversation(r, store.conversation_meta_key(uid, cid), {
            'encrypted': True, 'title': 'synthetic private title',
            'messages': [{'role': role, 'content': 'synthetic private message', **extra}],
        })
    assert tuple(get_conn().execute('SELECT * FROM conversations WHERE id=?', (cid,)).fetchone()) == before_sql
    assert {k: r.dump(k) for k in r.scan_iter()} == before_redis
    assert len(rows(env)) == 1



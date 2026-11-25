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


def test_legacy_count_diff_reproduces_overwrite(env):
    """Exact pre-fix equal-count algorithm: fresh assistant replaces the event slot."""
    _, db, uid, cid, keys = env
    session = old_view(env)
    receipt(env)
    event = poll_task_events(uid, cid, arrival="trigger")[0]
    event["_msg_id"] = "legacy-event-" + uuid4().hex
    db.append_messages(cid, [event], owner_id=uid, keys=keys)
    session.messages.append({'role': 'assistant', 'content': 'synthetic answer'})
    assert len(session.messages) == db.count_messages(cid, owner_id=uid)
    db.replace_message(cid, len(session.messages) - 1, session.messages[-1], owner_id=uid, keys=keys)
    row = get_conn().execute('SELECT is_canonical,superseded_by FROM messages WHERE msg_id=?',
                             (event['_msg_id'],)).fetchone()
    assert row[0] == 0 and row[1] == session.messages[-1]["_msg_id"]
    # Exact pre-fix identity scheme + equal-count sync loses the canonical card.


@pytest.mark.parametrize('turns', [1, 3])
def test_stale_run_preserves_each_turn_and_assistant(env, turns):
    r, db, uid, cid, keys = env
    session = old_view(env)
    for n in range(1, turns + 1):
        assert receipt(env, f'turn-{n}', f'start-{n}')['notification_queued']
        assert not receipt(env, f'turn-{n}', f'steer-{n}')['notification_queued']
    events = publish(env)
    assert len(events) == turns
    assert r.llen(store.pending_task_events_key(uid, cid)) == turns
    session.messages.append({'role': 'assistant', 'content': 'synthetic answer'})
    sync_session(db, session, keys=keys)
    loaded = old_view(env).messages
    assert [m['role'] for m in loaded] == ['user'] * (turns + 1) + ['assistant']
    assert len({m['_msg_id'] for m in loaded}) == turns + 2
    assert r.llen(store.pending_task_events_key(uid, cid)) == 0
    assert all(m.get('content_ciphertext') and not m.get('content') for m in rows(env))
    assert receipt(env)['should_notify']  # ACK replay can wake, cannot enqueue twice.
    assert not poll_task_events(uid, cid)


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


def test_missing_key_and_failed_write_retain_receipt(env, monkeypatch):
    r, db, uid, cid, keys = env
    receipt(env)
    messages = poll_task_events(uid, cid)
    with pytest.raises(ValueError, match='K_conv'):
        db.append_messages(cid, messages, owner_id=uid)
    assert len(rows(env)) == 1
    original = message_data.save_message
    def busy(*args, **kwargs):
        raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(message_data, 'save_message', busy)
    with pytest.raises(sqlite3.OperationalError):
        publish(env)
    assert r.llen(store.pending_task_events_key(uid, cid)) == 1
    assert len(rows(env)) == 1
    monkeypatch.setattr(message_data, 'save_message', original)
    publish(env)
    session = old_view(env)
    sync_session(db, session, keys=keys)
    assert len(rows(env)) == 2
    assert r.llen(store.pending_task_events_key(uid, cid)) == 0


def test_commit_then_disconnect_replays_without_duplicate(env, monkeypatch):
    r, db, uid, cid, keys = env
    receipt(env)
    session = old_view(env)
    session.messages.extend(poll_task_events(uid, cid))
    original = r.lrem
    monkeypatch.setattr(r, 'lrem', lambda *args: (_ for _ in ()).throw(ConnectionError('synthetic disconnect')))
    with pytest.raises(ConnectionError):
        sync_session(db, session, keys=keys)
    assert len(rows(env)) == 2
    monkeypatch.setattr(r, 'lrem', original)
    sync_session(db, session, keys=keys)
    assert len(rows(env)) == 2
    assert r.llen(store.pending_task_events_key(uid, cid)) == 0


def test_regenerate_keeps_explicit_truncation_semantics(env):
    _, db, uid, cid, keys = env
    receipt(env)
    publish(env)
    session = old_view(env)
    session.messages.append({'role': 'assistant', 'content': 'answer'})
    sync_session(db, session, keys=keys)
    event_id = session.messages[1]['_msg_id']
    session.rewind_to_task_event(message_id=event_id, consent=True)
    sync_session(db, session, keys=keys)
    assert [m['_msg_id'] for m in rows(env)] == [session.messages[0]['_msg_id'], event_id]
    session.messages[:] = session.messages[:1]
    sync_session(db, session, keys=keys)
    assert len(rows(env)) == 1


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


def test_mid_batch_failure_rolls_back_messages_and_cache_then_retries(env, monkeypatch):
    r, db, uid, cid, keys = env
    receipt(env)
    messages = poll_task_events(uid, cid) + [{'role': 'assistant', 'content': 'second message'}]
    original = message_data.save_message
    writes = 0
    def fail_second(*args, **kwargs):
        nonlocal writes
        writes += 1
        if writes == 2:
            raise sqlite3.OperationalError('synthetic disk failure')
        return original(*args, **kwargs)
    before = {k: r.dump(k) for k in r.scan_iter()}
    monkeypatch.setattr(message_data, 'save_message', fail_second)
    with pytest.raises(sqlite3.OperationalError):
        db.append_messages(cid, messages, owner_id=uid, keys=keys)
    assert len(rows(env)) == 1
    assert {k: r.dump(k) for k in r.scan_iter()} == before
    monkeypatch.setattr(message_data, 'save_message', original)
    db.append_messages(cid, messages, owner_id=uid, keys=keys)
    assert len(rows(env)) == 3


def test_commit_failure_does_not_ack_or_publish_indexes(env, monkeypatch):
    from infra import sqlite as sql
    r, db, uid, cid, keys = env
    receipt(env)
    session = old_view(env)
    session.messages.extend(poll_task_events(uid, cid))
    real = get_conn()
    class FailingCommit:
        def __getattr__(self, name):
            return getattr(real, name)
        def execute(self, statement, *args):
            if statement == 'COMMIT':
                raise sqlite3.OperationalError('synthetic commit failure')
            return real.execute(statement, *args)
    before = {k: r.dump(k) for k in r.scan_iter()}
    monkeypatch.setattr(sql, 'get_conn', lambda: FailingCommit())
    with pytest.raises(sqlite3.OperationalError, match='commit failure'):
        sync_session(db, session, keys=keys)
    assert len(rows(env)) == 1
    assert {k: r.dump(k) for k in r.scan_iter()} == before
    monkeypatch.setattr(sql, 'get_conn', lambda: real)
    sync_session(db, session, keys=keys)
    assert len(rows(env)) == 2
    assert r.llen(store.pending_task_events_key(uid, cid)) == 0


def test_actual_sqlite_busy_retains_event(env):
    from infra.sqlite import DB_PATH
    r, _, uid, cid, _ = env
    receipt(env)
    blocker = sqlite3.connect(str(DB_PATH), isolation_level=None)
    conn = get_conn()
    conn.execute('PRAGMA busy_timeout=10')
    try:
        blocker.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            publish(env)
        assert r.llen(store.pending_task_events_key(uid, cid)) == 1
    finally:
        blocker.execute('ROLLBACK')
        blocker.close()
        conn.execute('PRAGMA busy_timeout=5000')
    publish(env)
    assert len(rows(env)) == 2


def test_duplicate_batch_and_late_receipt_after_regeneration_do_not_resurrect(env):
    r, db, uid, cid, keys = env
    receipt(env)
    events = poll_task_events(uid, cid)
    db.append_messages(cid, events + events, owner_id=uid, keys=keys)
    assert len(rows(env)) == 2
    session = old_view(env)
    session.messages[:] = session.messages[:1]
    sync_session(db, session, keys=keys)
    # Receipt was deliberately still pending when the card was discarded.
    assert r.llen(store.pending_task_events_key(uid, cid)) == 1
    assert poll_task_events(uid, cid) == []
    assert r.llen(store.pending_task_events_key(uid, cid)) == 0
    assert len(rows(env)) == 1


def test_real_immediate_publisher_keeps_wake_until_run_consumes(env, monkeypatch):
    import server
    from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv
    r, db, uid, cid, keys = env
    monkeypatch.setattr(server, 'redis_client_user', r)
    session = old_view(env)
    receipt(env)
    with pytest.raises(ValueError, match='K_conv'):
        server._persist_pending_task_events_now(uid, cid)
    token = set_active_kconv(keys['k_conv'])
    try:
        assert server._persist_pending_task_events_now(uid, cid) == 1
        assert server._persist_pending_task_events_now(uid, cid) == 1
    finally:
        clear_active_kconv(token)
    assert len(rows(env)) == 2
    assert r.ttl(store.pending_task_events_key(uid, cid)) == -1
    session.messages.append({'role': 'assistant', 'content': 'concurrent answer'})
    sync_session(db, session, keys=keys)
    assert len(rows(env)) == 3
    assert r.llen(store.pending_task_events_key(uid, cid)) == 0


def test_streaming_tail_update_survives_completion_appended_after_it(env):
    _, db, uid, cid, keys = env
    db.append_messages(cid, [{'role': 'assistant', 'content': 'partial'}], owner_id=uid, keys=keys)
    session = old_view(env)
    receipt(env)
    publish(env)
    session.messages[-1].pop('content_ciphertext', None)
    session.messages[-1]['content'] = 'finished answer'
    sync_session(db, session, keys=keys)
    reloaded = old_view(env).messages
    assert reloaded[1]['content'] == 'finished answer'
    assert reloaded[2]['kind'] == 'task_event'
    assert len(reloaded) == 3


def test_replayed_receipt_after_dedup_expiry_uses_committed_card(env):
    r, db, uid, cid, keys = env
    receipt(env)
    publish(env)
    original = rows(env)[1]
    # Simulate dedup marker expiry, without expiring the recoverable queue.
    r.delete('codex_done:' + original['task_event']['notification_id'])
    receipt(env, task='replayed-start')
    session = old_view(env)
    session.messages.extend(poll_task_events(uid, cid))
    sync_session(db, session, keys=keys)
    assert len(rows(env)) == 2
    assert rows(env)[1]['_msg_id'] == original['_msg_id']
    assert rows(env)[1]['content_ciphertext'] == original['content_ciphertext']
    assert r.llen(store.pending_task_events_key(uid, cid)) == 0


def test_cross_process_append_cannot_collide_with_publication(env):
    import os
    import subprocess
    import sys
    from infra.sqlite import DB_PATH
    _, _, uid, cid, _ = env
    script = '''
import sys
sys.path.insert(0, 'backend')
import config, tempfile
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
with tempfile.NamedTemporaryFile(suffix='.pem', delete=False) as key_file:
    key_file.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()))
    config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = key_file.name
from redis import Redis
from agent.conversation_system.flops_database import FlopsDatabase
from infra import redis_clients
r = Redis()
redis_clients.redis_client_user = r
db = FlopsDatabase(r)
for n in range(5):
    db.append_messages(sys.argv[2], [{'role':'assistant','content':f'child answer {n}'}],
                       owner_id=sys.argv[1], keys={'k_conv': b'n'*32})
'''
    child = subprocess.Popen([sys.executable, '-c', script, uid, cid],
                             env={**os.environ, "FLOPS_SQLITE_PATH": str(DB_PATH)},
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for n in range(1, 6):
        receipt(env, f'turn-{n}', f'start-{n}')
        publish(env)
    stdout, stderr = child.communicate(timeout=30)
    assert child.returncode == 0, (stdout, stderr)
    result = rows(env)
    assert len(result) == 11
    assert len({m['_msg_index'] for m in result}) == 11
    assert sum(m.get('kind') == 'task_event' for m in result) == 5


def test_direct_tail_identity_reissue_then_completion_is_not_a_rewind(env):
    _, db, uid, cid, keys = env
    db.append_messages(cid, [{'role': 'assistant', 'content': 'partial'}], owner_id=uid, keys=keys)
    session = old_view(env)
    session.messages[-1].pop('content_ciphertext', None)
    session.messages[-1]['content'] = 'updated answer'
    db.replace_message(cid, 1, session.messages[-1], owner_id=uid, keys=keys)
    receipt(env)
    publish(env)
    sync_session(db, session, keys=keys)
    assert len(rows(env)) == 3
    assert old_view(env).messages[1]['content'] == 'updated answer'

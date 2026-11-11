"""Durable input invariants against isolated SQLite, including real transaction crashes."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import uuid
import pytest

from agent.conversation_system.data import inbound, conversation, message
from infra.sqlite import get_conn


@pytest.fixture
def env():
    conversation.init_schema()
    message.init_schema()
    inbound.init_schema()
    uid='test-inbound-'+uuid.uuid4().hex
    cid=uuid.uuid4().hex
    conversation.save_conversation({'id':cid,'user_id':uid,'title':'test'})
    return uid,cid


def accept(env, mid='client-one'):
    return inbound.accept(*env,mid,{'role':'user','content':'hello'},'hash',encrypted=False)


def append_for(item):
    def append(conn,mid):
        message.save_message({'_msg_id':mid,'conversation_id':item['conversation_id'],
            'user_id':item['user_id'],'role':'user','content':'hello','_msg_index':0},connection=conn)
    return append


def test_two_devices_same_identity_accept_once(env):
    with ThreadPoolExecutor(2) as pool:
        result=list(pool.map(lambda _:accept(env),range(2)))
    assert result[0] == result[1]
    assert len(inbound.pending(*env)) == 1


def test_different_ids_identical_content_are_distinct(env):
    accept(env,'one');accept(env,'two')
    assert len(inbound.pending(*env))==2


def test_same_id_different_payload_conflicts(env):
    accept(env)
    with pytest.raises(inbound.Conflict):
        inbound.accept(*env,'client-one',{'content':'other'},'different',encrypted=False)


def test_reading_next_input_reserves_nothing_and_never_removes_it(env):
    accept(env)
    first=inbound.next_input(*env)
    again=inbound.next_input(*env)
    assert first['client_msg_id']==again['client_msg_id']=='client-one'
    assert len(inbound.pending(*env))==1

def test_crash_between_append_and_receipt_rolls_back_both(env):
    accept(env);item=inbound.next_input(*env)
    def crash(conn,mid):
        append_for(item)(conn,mid)
        raise RuntimeError('process interrupted before receipt commit')
    with pytest.raises(RuntimeError):inbound.deliver(item,crash)
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0]==0
    assert inbound.get(*env,'client-one')['state']=='pending'
    mid=inbound.deliver(item,append_for(item),run_id='run-a')
    receipt=inbound.get(*env,'client-one')
    assert (receipt['message_id'],receipt['state'],receipt['run_id'])==(mid,'delivered','run-a')
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0]==1

def test_delivered_input_is_final_and_never_appended_or_replayed_again(env):
    accept(env);item=inbound.next_input(*env)
    assert inbound.deliver(item,append_for(item))
    # A stale copy of the same item (e.g. two concurrent attempts) appends nothing.
    assert inbound.deliver(item,lambda *_:pytest.fail('duplicate append')) is None
    # Delivered input is history: no longer listed, scheduled or offered to a run.
    assert inbound.next_input(*env) is None
    assert inbound.pending(*env)==[]
    assert env not in inbound.ready_conversations()

def test_concurrent_deliveries_of_one_input_append_exactly_once(env):
    accept(env)
    item=inbound.next_input(*env)
    with ThreadPoolExecutor(4) as pool:
        mids=list(pool.map(lambda _:inbound.deliver(dict(item),append_for(item)),range(4)))
    assert len([m for m in mids if m])==1
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0]==1


def test_cancelled_input_is_never_delivered(env):
    accept(env)
    item=inbound.next_input(*env)
    assert inbound.cancel(*env,'client-one')
    assert inbound.deliver(item,lambda *_:pytest.fail('cancelled input appended')) is None

def test_ciphertext_survives_without_keys(env):
    inbound.accept(*env,'encrypted',{'content_ciphertext':'opaque','role':'user'},'hash',encrypted=True)
    inbound.mark_waiting_key(inbound.next_input(*env),'no key')
    assert inbound.pending(*env)[0]['content_ciphertext']=='opaque'
    assert inbound.get(*env,'encrypted')['state']=='waiting_key'
    # Waiting inputs stay deliverable for a keyed run but are not auto-scheduled.
    assert inbound.next_input(*env)['client_msg_id']=='encrypted'
    assert env not in inbound.ready_conversations()
    with pytest.raises(ValueError):
        inbound.accept(*env,'unsafe',{'content':'plaintext'},'hash',encrypted=True)

def test_cancel_is_explicit_and_never_removes_receipt(env):
    accept(env)
    assert inbound.cancel(*env,'client-one')
    assert inbound.pending(*env)==[]
    assert inbound.get(*env,'client-one')['state']=='cancelled'


def test_migration_idempotent_backup_and_safe_rollback(tmp_path):
    from agent.conversation_system.data.migrate_inbound import migrate
    path=str(tmp_path/'migration.sqlite');backup=str(tmp_path/'before.sqlite')
    with sqlite3.connect(path) as conn:conn.execute('CREATE TABLE conversations(id TEXT PRIMARY KEY)')
    migrate(path,backup=backup);migrate(path)
    with sqlite3.connect(backup) as conn:
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='conversation_inbound'").fetchone()[0]==0
    migrate(path,rollback=True);migrate(path,rollback=True)


def test_process_death_before_delivery_commit_is_recoverable(env):
    """An actual child exit, not merely an exception caught by the transaction wrapper."""
    import multiprocessing
    import os
    import threading
    from infra import sqlite as db
    accept(env)
    def child():
        db._local = threading.local()
        item = inbound.next_input(*env)
        def crash(conn, mid):
            append_for(item)(conn, mid)
            os._exit(27)
        inbound.deliver(item, crash)
    process = multiprocessing.get_context('fork').Process(target=child)
    process.start()
    process.join(timeout=5)
    assert process.exitcode == 27
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0] == 0
    # No lease to expire: the input is immediately deliverable again.
    recovered = inbound.next_input(*env)
    assert recovered is not None
    inbound.deliver(recovered, append_for(recovered))
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0] == 1

def test_injection_changes_preference_without_removing_input(env):
    accept(env)
    assert inbound.request_injection(*env, 'client-one')
    assert inbound.injections(*env) == ['client-one']
    item = inbound.next_input(*env,client_msg_id='client-one')
    assert item['payload']['arrival'] == 'injection'
    inbound.deliver(item,append_for(item))
    assert inbound.injections(*env) == []
    assert inbound.get(*env,'client-one')['state'] == 'delivered'

def test_named_input_is_delivered_out_of_order_without_blocking_the_rest(env):
    accept(env,'one');accept(env,'two')
    two=inbound.next_input(*env,client_msg_id='two')
    inbound.deliver(two,append_for(two))
    assert inbound.next_input(*env)['client_msg_id']=='one'


def test_legacy_lease_states_are_normalized_once(env):
    accept(env,'stuck-processing');accept(env,'stuck-delivered')
    conn=get_conn()
    conn.execute("UPDATE conversation_inbound SET state='processing',lease_owner='dead',lease_until=1,version=7 WHERE client_msg_id='stuck-processing'")
    conn.execute("UPDATE conversation_inbound SET state='delivered',message_id='m',delivered_at=1,lease_owner='dead',lease_until=1 WHERE client_msg_id='stuck-delivered'")
    assert inbound.normalize_legacy_states()>=1
    assert inbound.get(*env,'stuck-processing')['state']=='pending'
    assert inbound.get(*env,'stuck-delivered')['state']=='delivered'
    assert [p['id'] for p in inbound.pending(*env)]==['stuck-processing']
    assert inbound.normalize_legacy_states()==0

def test_cache_failure_after_commit_keeps_single_history_row(env, request):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import redis
    from agent.conversation_system import durable_input
    accept(env)
    first=inbound.next_input(*env)
    broken=Mock()
    broken.get.return_value=None
    broken.pipeline.side_effect=OSError('Redis offline')
    with pytest.raises(OSError):
        durable_input.deliver(first,session=SimpleNamespace(messages=[],meta={}),key=None,redis=broken)
    assert inbound.get(*env,'client-one')['state']=='delivered'
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0]==1
    # The committed input is history; a retry appends nothing and the cache is rebuilt
    # from SQLite on the next delivery or load.
    r=redis.Redis(unix_socket_path=request.config._flops_test_redis_socket,decode_responses=True)
    assert durable_input.deliver(first,session=SimpleNamespace(messages=[{}],meta={}),key=None,redis=r)==[]
    durable_input.repair_input_cache(first,r)
    assert r.llen('conversation:'+env[0]+':'+env[1]+':message_order')==1
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0]==1

def test_missing_redis_order_cannot_overwrite_a_delivered_user(env, request):
    import json
    import redis
    from agent.conversation_system.flops_database import FlopsDatabase
    accept(env)
    item=inbound.next_input(*env)
    mid=inbound.deliver(item,append_for(item))
    r=redis.Redis(unix_socket_path=request.config._flops_test_redis_socket,decode_responses=True)
    r.set('conversation:'+env[0]+':'+env[1],json.dumps({'id':env[1],'user_id':env[0],'message_count':0}))
    db=FlopsDatabase(r)
    db.append_messages(env[1],[{'role':'assistant','content':'reply'}],owner_id=env[0])
    rows=get_conn().execute('SELECT msg_id,role FROM messages WHERE conversation_id=? AND is_canonical=1 ORDER BY msg_index',(env[1],)).fetchall()
    assert [(row['msg_id'],row['role']) for row in rows][0] == (mid,'user')
    assert len(rows)==2


def test_legacy_import_crash_after_sqlite_commit_is_idempotent(env, request, monkeypatch):
    import json
    import redis
    from agent.conversation_system import durable_input
    r=redis.Redis(unix_socket_path=request.config._flops_test_redis_socket,decode_responses=True)
    queue='pending_send_queue:'+env[0]+':'+env[1]
    r.rpush(queue,json.dumps({'id':'legacy-stable','role':'user','content':'kept'}))
    remove=r.lrem
    monkeypatch.setattr(r,'scan_iter',lambda match: [queue] if match=='pending_send_queue:*' else [])
    monkeypatch.setattr(r,'lrem',lambda *a:(_ for _ in ()).throw(OSError('process lost Redis after commit')))
    with pytest.raises(OSError):durable_input.import_legacy_queues(r)
    assert inbound.get(*env,'legacy-stable') is not None
    assert r.llen(queue)==1
    monkeypatch.setattr(r,'lrem',remove)
    assert durable_input.import_legacy_queues(r)==1
    assert r.llen(queue)==0
    assert len(inbound.pending(*env))==1


def test_missing_key_delivery_keeps_ciphertext_and_waits(env):
    from agent.conversation_system import durable_input
    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    payload=encrypt_message_for_storage({'role':'user','content':'private'},b'k'*32)
    inbound.accept(*env,'encrypted',payload,'same-fingerprint',encrypted=True)
    item=inbound.next_input(*env)
    assert durable_input.deliver(item,session=None,key=None,redis=None)==[]
    receipt=inbound.get(*env,'encrypted')
    assert receipt['state']=='waiting_key'
    assert receipt['message_id'] is None
    assert inbound.pending(*env)[0]['content_ciphertext']==payload['content_ciphertext']

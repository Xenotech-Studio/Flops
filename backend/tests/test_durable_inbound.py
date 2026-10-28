"""Durable input invariants against isolated SQLite, including real transaction crashes."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import time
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


def test_claim_does_not_remove_only_copy_and_expiry_reclaims(env):
    accept(env)
    first=inbound.claim(*env,now=100,seconds=10)
    assert len(inbound.pending(*env))==1
    assert inbound.claim(*env,now=109) is None
    second=inbound.claim(*env,now=111)
    assert second['version']>first['version']
    with pytest.raises(inbound.Conflict):
        with inbound.write() as conn:inbound.assert_claim(conn,first,now=112)
    with inbound.write() as conn:inbound.assert_claim(conn,second,now=112)


def test_crash_between_append_and_receipt_rolls_back_both(env):
    accept(env);item=inbound.claim(*env)
    def crash(conn,mid):
        append_for(item)(conn,mid)
        raise RuntimeError('process interrupted before receipt commit')
    with pytest.raises(RuntimeError):inbound.deliver(item,crash)
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0]==0
    assert inbound.get(*env,'client-one')['message_id'] is None
    mid=inbound.deliver(item,append_for(item))
    assert inbound.get(*env,'client-one')['message_id']==mid
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0]==1


def test_delivered_retry_never_appends_twice(env):
    accept(env);item=inbound.claim(*env)
    first=inbound.deliver(item,append_for(item))
    assert inbound.deliver(item,lambda *_:pytest.fail('duplicate append'))==first
    inbound.release(item,state='pending')
    recovered=inbound.claim(*env)
    assert inbound.deliver(recovered,lambda *_:pytest.fail('duplicate after recovery'))==first


def test_stale_consumer_cannot_deliver_or_complete(env):
    accept(env);first=inbound.claim(*env,now=time.time()-20,seconds=1)
    second=inbound.claim(*env)
    with pytest.raises(inbound.Conflict):inbound.deliver(first,append_for(first))
    with pytest.raises(inbound.Conflict):inbound.release(first,state='completed')
    inbound.deliver(second,append_for(second))


def test_ciphertext_survives_without_keys(env):
    receipt=inbound.accept(*env,'encrypted',{'content_ciphertext':'opaque','role':'user'},'hash',encrypted=True)
    item=inbound.claim(*env)
    inbound.release(item,state='waiting_key')
    assert inbound.pending(*env)[0]['content_ciphertext']=='opaque'
    assert inbound.get(*env,'encrypted')['state']=='waiting_key'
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
        item = inbound.claim(*env, seconds=0.05)
        def crash(conn, mid):
            append_for(item)(conn, mid)
            os._exit(27)
        inbound.deliver(item, crash)
    process = multiprocessing.get_context('fork').Process(target=child)
    process.start()
    process.join(timeout=5)
    assert process.exitcode == 27
    time.sleep(0.06)
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0] == 0
    recovered = inbound.claim(*env)
    assert recovered is not None
    inbound.deliver(recovered, append_for(recovered))
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0] == 1


def test_injection_changes_preference_without_removing_input(env):
    accept(env)
    assert inbound.request_injection(*env, 'client-one')
    assert inbound.injections(*env) == ['client-one']
    item = inbound.claim(*env,owner='active-run',client_msg_id='client-one')
    assert item['payload']['arrival'] == 'injection'
    inbound.deliver(item,append_for(item))
    assert inbound.injections(*env) == []
    assert inbound.get(*env,'client-one')['state'] == 'delivered'


def test_same_run_can_claim_injection_without_fencing_its_original_input(env):
    accept(env,'one');accept(env,'two')
    first=inbound.claim(*env,owner='run')
    second=inbound.claim(*env,owner='run',client_msg_id='two')
    assert first['version'] == second['version']
    inbound.release(first,state='completed')
    with inbound.write() as conn: inbound.assert_claim(conn,second)
    assert not inbound.ready_to_claim(*env)
    inbound.release(second,state='completed')
    assert inbound.ready_to_claim(*env)


def test_cache_failure_after_commit_retries_without_duplicate_history(env, request):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import redis
    from agent.conversation_system import durable_input
    accept(env)
    first=inbound.claim(*env)
    broken=Mock()
    broken.get.return_value=None
    broken.pipeline.side_effect=OSError('Redis offline')
    with pytest.raises(OSError):
        durable_input.deliver(first,session=SimpleNamespace(messages=[],meta={}),key=None,redis=broken)
    assert inbound.get(*env,'client-one')['message_id']
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0]==1
    inbound.release(first)
    recovered=inbound.claim(*env)
    r=redis.Redis(unix_socket_path=request.config._flops_test_redis_socket,decode_responses=True)
    assert durable_input.deliver(recovered,session=SimpleNamespace(messages=[{}],meta={}),key=None,redis=r)==[]
    assert r.llen('conversation:'+env[0]+':'+env[1]+':message_order')==1
    assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(env[1],)).fetchone()[0]==1


def test_missing_redis_order_cannot_overwrite_a_delivered_user(env, request):
    import json
    import redis
    from agent.conversation_system.flops_database import FlopsDatabase
    accept(env)
    item=inbound.claim(*env)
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
    claim=inbound.claim(*env)
    assert durable_input.deliver(claim,session=None,key=None,redis=None)==[]
    receipt=inbound.get(*env,'encrypted')
    assert receipt['state']=='waiting_key'
    assert receipt['message_id'] is None
    assert inbound.pending(*env)[0]['content_ciphertext']==payload['content_ciphertext']

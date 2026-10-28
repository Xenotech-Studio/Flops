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

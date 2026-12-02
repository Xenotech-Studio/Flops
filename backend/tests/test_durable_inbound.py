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

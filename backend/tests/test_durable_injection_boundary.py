"""Both inbox boundaries resolve durable references before history and wire."""
import asyncio
import ast
import json
import os
import sqlite3
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import redis

from agent.conversation_system import durable_input, flops_runner
from agent.conversation_system.data import conversation, inbound, message
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.inbox import FlopsInbox
from flops_agent.seams.database import sync_session
from infra import sqlite as sql


@pytest.mark.parametrize('boundary',['step','turn'])
@pytest.mark.parametrize('encrypted',[False,True])
def test_durable_injection_boundary(request, monkeypatch, tmp_path, boundary, encrypted):
    uid,cid='test-injection','test-injection-'+uuid.uuid4().hex
    key=b'k'*32 if encrypted else None
    conversation.save_conversation({'id':cid,'user_id':uid,'title':'fixture','encrypted':encrypted})
    r=redis.Redis(unix_socket_path=request.config._flops_test_redis_socket,decode_responses=True)
    r.set(f'conversation:{uid}:{cid}',json.dumps({'id':cid,'user_id':uid,'encrypted':encrypted}))
    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    seed={'_msg_id':'test-answer-'+cid,'_msg_index':0,'user_id':uid,'conversation_id':cid,'role':'assistant','content':'previous answer'}
    message.save_message(encrypt_message_for_storage(seed,key) if key else seed)
    durable_input.receive(uid,cid,'logical-input',{'role':'user','content':[{'type':'text','text':'injected fixture'}]},key)
    assert inbound.request_injection(uid,cid,'logical-input')
    # WAL-safe copy; all execution below writes only this isolated copy.
    with sqlite3.connect(tmp_path/'copy.sqlite') as copy:sql.get_conn().backup(copy)
    monkeypatch.setattr(sql,'DB_PATH',tmp_path/'copy.sqlite')
    monkeypatch.setattr(sql,'_local',threading.local())
    monkeypatch.setattr(flops_runner.redis_clients,'redis_client_user',r)
    db=FlopsDatabase(r)
    runner=flops_runner.FlopsRunner.__new__(flops_runner.FlopsRunner)
    runner.session=FlopsSession(cid,owner_id=uid,messages=[seed],meta={})
    runner.chat_messages=runner.session.messages
    runner.runtime=SimpleNamespace(database=db,inbox=FlopsInbox())
    runner.user_id,runner.conversation_id,runner.keys=uid,cid,{'k_conv':key}
    runner.chat_run_id='test-injection-run';runner.request_id='test-injection';runner.request_start_time=0
    runner._step_arrivals=[]
    runner._drain_task_events_at_turn_end=AsyncMock(return_value=[])
    async def persist():sync_session(db,runner.session,keys=runner.keys)
    runner._sync_messages_and_touch=persist
    frames=[]
    async def emit(event):frames.append(event.payload)
    runner.emit=emit
    before=os.environ.get('FLOPS_INJECTION_BEFORE')
    if before and boundary=='turn':
        tree=ast.parse(Path(before).read_text())
        node=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name=='_turn_end')
        namespace=vars(flops_runner).copy()
        exec(compile(ast.Module(body=[node],type_ignores=[]),before,'exec'),namespace)
        runner._turn_end=namespace['_turn_end'].__get__(runner)
    async def execute():
        if boundary=='turn':
            await runner._turn_end()
        else:
            arrived=await runner.pending_step_input()
            resolved=runner.append_arrivals(arrived)
            assert len(resolved)==1
            assert resolved[0]['content']==[{'type':'text','text':'injected fixture'}]
            assert runner._step_arrivals==resolved
        if hasattr(runner,'_inbound_heartbeat'):runner._inbound_heartbeat.cancel()
    asyncio.run(execute())
    if before and boundary=='turn':
        assert frames[0]['content'] is None
        assert inbound.get(uid,cid,'logical-input')['message_id'] is None
        print('INJECTION_BEFORE',json.dumps({'frames':frames,'pending_pin':{'id':'logical-input','text':'injected fixture'}}))
    else:
        rows=message.canonical_message_ids(cid,owner_id=uid)
        assert len(rows)==2
        assert all('_durable_input_id' not in m for m in runner.session.messages)
        receipt=inbound.get(uid,cid,'logical-input')
        assert receipt['message_id']==rows[-1]
        if boundary=='turn':
            assert frames==[{'type':'user_injection','content':[{'type':'text','text':'injected fixture'}],
                            'metadata':{'client_msg_id':'logical-input'},'arrival':'injection',
                            '_msg_id':rows[-1],'client_msg_id':'logical-input'}]
            assert runner._step_arrivals==[]
        print('INJECTION_AFTER',json.dumps({'boundary':boundary,'encrypted':encrypted,'frames':frames,'receipt':receipt}))

"""Optional Electron/HTTP integration against real input endpoints, no agent work."""
import ast
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
import redis
import uvicorn
from fastapi import FastAPI

@pytest.mark.skipif(not os.environ.get('FLOPS_INJECTION_UI_PROBE'),reason='requires compiled renderer probe and Electron display')
@pytest.mark.parametrize('client',['Desktop','Web'])
def test_injection_http_ui(request,monkeypatch,tmp_path,client):
    import server
    from agent.conversation_system import durable_input,flops_runner
    from agent.conversation_system.data import conversation,message,inbound
    from agent.conversation_system.flops_database import FlopsDatabase
    from agent.conversation_system.flops_session import FlopsSession
    from agent.conversation_system.inbox import FlopsInbox
    from flops_agent.seams.database import sync_session
    from infra import sqlite as sql
    uid,cid='test-injection-http','test-injection-http-'+uuid.uuid4().hex
    conversation.save_conversation({'id':cid,'user_id':uid,'title':'fixture'})
    seed={'_msg_id':'fixture-answer','_msg_index':0,'user_id':uid,'conversation_id':cid,'role':'assistant','content':'previous answer'}
    message.save_message(seed)
    with sqlite3.connect(tmp_path/'copy.sqlite') as copy:sql.get_conn().backup(copy)
    monkeypatch.setattr(sql,'DB_PATH',tmp_path/'copy.sqlite');monkeypatch.setattr(sql,'_local',threading.local())
    r=redis.Redis(unix_socket_path=request.config._flops_test_redis_socket,decode_responses=True)
    r.set(f'conversation:{uid}:{cid}',json.dumps({'id':cid,'user_id':uid,'active_chat_v2_run_id':'fixture-run'}))
    monkeypatch.setattr(server,'redis_client_user',r);monkeypatch.setattr(flops_runner.redis_clients,'redis_client_user',r)
    monkeypatch.setattr(server,'runtime',SimpleNamespace(active_run=lambda *a,**k:object()))
    monkeypatch.setattr(server._conversation_refs,'prepare_refs',lambda *a:([],{}))
    db=FlopsDatabase(r)
    app=FastAPI()
    app.dependency_overrides[server.get_current_user_id]=lambda:uid
    for route in server.app.routes:
        if getattr(route,'name','') in {'enqueue_send_message','inject_send_queue_item_endpoint'}:
            app.add_api_route(route.path,route.endpoint,methods=list(route.methods))
    @app.get('/fixture/info')
    async def info():return {'cid':cid}
    @app.get('/fixture/history')
    async def history():return db.load_messages(cid,owner_id=uid)
    @app.post('/fixture/consume')
    async def consume():
        runner=flops_runner.FlopsRunner.__new__(flops_runner.FlopsRunner)
        runner.session=FlopsSession(cid,owner_id=uid,messages=db.load_messages(cid,owner_id=uid),meta={})
        runner.chat_messages=runner.session.messages
        runner.runtime=SimpleNamespace(database=db,inbox=FlopsInbox())
        runner.user_id,runner.conversation_id,runner.keys=uid,cid,None
        runner.chat_run_id='fixture-run';runner.request_id='fixture';runner.request_start_time=0;runner._step_arrivals=[]
        runner._drain_task_events_at_turn_end=AsyncMock(return_value=[])
        async def persist():sync_session(db,runner.session)
        runner._sync_messages_and_touch=persist
        frames=[]
        async def emit(event):frames.append(event.payload)
        runner.emit=emit
        before=os.environ.get('FLOPS_INJECTION_BEFORE')
        if before:
            tree=ast.parse(Path(before).read_text());node=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name=='_turn_end')
            namespace=vars(flops_runner).copy();exec(compile(ast.Module(body=[node],type_ignores=[]),before,'exec'),namespace)
            runner._turn_end=namespace['_turn_end'].__get__(runner)
        await runner._turn_end()
        if hasattr(runner,'_inbound_heartbeat'):runner._inbound_heartbeat.cancel()
        return {'frames':frames,'db':inbound.get(uid,cid,'probe-input')}
    sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen(128)
    probe=uvicorn.Server(uvicorn.Config(app,log_level='error',lifespan='off'))
    thread=threading.Thread(target=probe.run,kwargs={'sockets':[sock]},daemon=True);thread.start()
    try:
        deadline=time.time()+10
        while not probe.started and time.time()<deadline:time.sleep(.01)
        assert probe.started
        env={**os.environ,'FLOPS_INJECTION_API':f'http://127.0.0.1:{sock.getsockname()[1]}'}
        result=subprocess.run(['xvfb-run','-a',str(Path('FlopsDesktop/node_modules/.bin/electron').resolve()),'--no-sandbox',os.environ['FLOPS_INJECTION_UI_PROBE'],client],env=env,capture_output=True,text=True,timeout=90)
        print('INJECTION_HTTP_UI',result.stdout,result.stderr)
        assert result.returncode==0,result.stdout+result.stderr
    finally:
        probe.should_exit=True;thread.join(10);sock.close();assert not thread.is_alive()

"""Real Electron IPC -> Desktop Core HTTP -> product cancel API, isolated databases."""
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from http.server import ThreadingHTTPServer

from fastapi import FastAPI
import redis
import uvicorn


def test_electron_queue_cancellation_receipts(request, monkeypatch, tmp_path):
    import shutil
    import pytest
    root=Path(__file__).resolve().parents[2]
    desktop=root/'FlopsDesktop'
    if not shutil.which('xvfb-run') or not (desktop/'node_modules/.bin/electron').exists():
        pytest.skip('Electron cancellation integration requires the Desktop dependencies and xvfb-run')
    import server
    from agent.conversation_system.data import conversation, inbound, message
    from infra.sqlite import get_conn
    monkeypatch.syspath_prepend(str(desktop))
    monkeypatch.setenv('FLOPS_INPUT_OUTBOX_PATH',str(tmp_path/'outbox.sqlite'))
    from python_core.shared.service.runtime_service import RuntimeService
    from python_core.shared.service.server import build_handler
    from python_core.client.remote import ClientRemote
    from python_core.client.input_outbox import InputOutbox
    uid='test-cancel-'+uuid.uuid4().hex; cid=uuid.uuid4().hex
    conversation.save_conversation({'id':cid,'user_id':uid,'title':'cancel probe'})
    for mid in ['pending','delivered','processing']:
        inbound.accept(uid,cid,mid,{'role':'user','content':'same text'},'hash',encrypted=False)
    delivered=inbound.next_input(uid,cid,client_msg_id='delivered')
    inbound.deliver(delivered,lambda conn,mid:message.save_message({'_msg_id':mid,
        'conversation_id':cid,'user_id':uid,'role':'user','content':'same text','_msg_index':0},connection=conn))
    # A row left by the retired lease protocol: still non-cancellable for clients.
    get_conn().execute("UPDATE conversation_inbound SET state='processing' WHERE user_id=? AND conversation_id=? AND client_msg_id='processing'",(uid,cid))
    # Exercise a copy of the isolated fixture database, never production storage.
    copy_path=tmp_path/'fixture-copy.sqlite'
    import sqlite3,os
    with sqlite3.connect(copy_path) as copy:get_conn().backup(copy)
    import infra.sqlite as sqlite_store
    monkeypatch.setattr(sqlite_store, 'DB_PATH', copy_path)
    monkeypatch.setattr(sqlite_store, '_local', threading.local())
    assert copy_path.stat().st_size > 0
    r=redis.Redis(unix_socket_path=request.config._flops_test_redis_socket,decode_responses=True)
    monkeypatch.setattr(server,'redis_client_user',r)
    app=FastAPI()
    for route in server.app.routes:
        if getattr(route,'name','') in {'cancel_durable_input','get_send_queue','get_input_receipt'}:
            app.add_api_route(route.path,route.endpoint,methods=list(route.methods))
    app.dependency_overrides[server.get_current_user_id]=lambda:uid
    sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen(128)
    port=sock.getsockname()[1]
    probe=uvicorn.Server(uvicorn.Config(app,log_level='error',lifespan='off'))
    thread=threading.Thread(target=probe.run,kwargs={'sockets':[sock]},daemon=True);thread.start()
    service=RuntimeService.__new__(RuntimeService)
    session=SimpleNamespace(user_id=uid,server_base_url=f'http://127.0.0.1:{port}',access_token='test',device_id='probe')
    service._load_session_or_raise=lambda:session
    service._resolve_kconv_for_conv=lambda *args:None
    service.client_remote=ClientRemote()
    scope=f'{session.server_base_url}:{uid}:{cid}'
    for mid in ['pending','delivered','processing']:InputOutbox().put(scope,mid,{'content':'same text'})
    core=ThreadingHTTPServer(('127.0.0.1',0),build_handler(service))
    ct=threading.Thread(target=core.serve_forever,daemon=True);ct.start()
    try:
        deadline=time.time()+10
        while not probe.started and time.time()<deadline:time.sleep(.01)
        assert probe.started
        electron=desktop/'node_modules/.bin/electron'
        env=os.environ.copy();env.pop('ELECTRON_RUN_AS_NODE',None)
        result=subprocess.run(['xvfb-run','-a',str(electron),'--no-sandbox',
            str(desktop/'tests/electronQueueCancellation.cjs'),f'http://127.0.0.1:{core.server_port}',cid,str(tmp_path)],
            cwd=desktop,env=env,capture_output=True,text=True,timeout=60)
        assert result.returncode==0,result.stdout+result.stderr
        assert 'ELECTRON_QUEUE_CANCEL_PASSED' in result.stdout
        print(result.stdout)
        print(f'QUEUE_CANCEL_HTTP backend_port={port} core_port={core.server_port} isolated_outbox={tmp_path}')
        assert inbound.get(uid,cid,'pending')['state']=='cancelled'
        assert inbound.get(uid,cid,'delivered')['state']=='delivered'
        assert inbound.get(uid,cid,'processing')['state']=='processing'
        assert InputOutbox().list(scope)==[]
        assert get_conn().execute('SELECT count(*) FROM messages WHERE conversation_id=?',(cid,)).fetchone()[0]==1
    finally:
        core.shutdown();core.server_close();ct.join(timeout=5)
        probe.should_exit=True;thread.join(timeout=10);sock.close()
        assert not thread.is_alive()

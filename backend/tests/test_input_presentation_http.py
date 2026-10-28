"""Two client presentation modules, real admission HTTP/Core, copied test DB; no agent."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from http.server import ThreadingHTTPServer

import pytest
import redis
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware


def test_idle_busy_failed_presentation_over_real_http(request, monkeypatch, tmp_path):
    root=Path(__file__).resolve().parents[2];desktop=root/'FlopsDesktop'
    if not shutil.which('xvfb-run') or not (desktop/'node_modules/.bin/electron').exists():
        pytest.skip('requires Desktop Electron dependencies and xvfb-run')
    import server
    import infra.sqlite as db
    from agent.conversation_system.data import conversation
    monkeypatch.syspath_prepend(str(desktop))
    monkeypatch.setenv('FLOPS_INPUT_OUTBOX_PATH',str(tmp_path/'outbox.sqlite'))
    monkeypatch.setenv('NO_PROXY','*')
    from python_core.shared.service.runtime_service import RuntimeService
    from python_core.shared.service.server import build_handler
    from python_core.client.remote import ClientRemote
    from python_core.client.input_outbox import InputOutbox
    uid='test-presentation-'+uuid.uuid4().hex
    cids={client+'-'+mode:uuid.uuid4().hex for client in ('web','desktop') for mode in ('idle','busy','failure')}
    for cid in cids.values():conversation.save_conversation({'id':cid,'user_id':uid,'title':'presentation'})
    with sqlite3.connect(tmp_path/'fixture-copy.sqlite') as copy:db.get_conn().backup(copy)
    monkeypatch.setattr(db,'DB_PATH',tmp_path/'fixture-copy.sqlite');monkeypatch.setattr(db,'_local',threading.local())
    r=redis.Redis(unix_socket_path=request.config._flops_test_redis_socket,decode_responses=True)
    for cid in cids.values():r.set(f'conversation:{uid}:{cid}',json.dumps({'id':cid,'user_id':uid,'encrypted':False}))
    monkeypatch.setattr(server,'redis_client_user',r)
    busy={cids['web-busy'],cids['desktop-busy']}
    monkeypatch.setattr(server,'runtime',SimpleNamespace(active_run=lambda cid,**kw:'fixture-busy' if cid in busy else None))
    monkeypatch.setattr(server,'_spawn_send_queue_drain_run',AsyncMock())
    monkeypatch.setattr(server._conversation_refs,'prepare_refs',lambda _r,_uid,_cid,_key,refs,*args:(refs,None))
    app=FastAPI();app.add_middleware(CORSMiddleware,allow_origins=['*'],allow_methods=['*'],allow_headers=['*'])
    rejected=set()
    @app.middleware('http')
    async def reject_once(req,call_next):
        if req.method=='POST' and req.url.path.endswith('/chat_v2'):
            body=await req.json();mid=body.get('client_msg_id','')
            if mid.endswith('-failure') and mid not in rejected:
                rejected.add(mid);return JSONResponse({'detail':'fixture admission refusal'},status_code=503)
        return await call_next(req)
    for route in server.app.routes:
        if getattr(route,'name','') in {'chat_stream','enqueue_send_message','get_send_queue','get_input_receipt'}:
            app.add_api_route(route.path,route.endpoint,methods=list(route.methods))
    app.dependency_overrides[server.get_current_user_id]=lambda:uid
    sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen(128);port=sock.getsockname()[1]
    probe=uvicorn.Server(uvicorn.Config(app,log_level='error',lifespan='off'))
    thread=threading.Thread(target=probe.run,kwargs={'sockets':[sock]},daemon=True);thread.start()
    service=RuntimeService.__new__(RuntimeService)
    session=SimpleNamespace(user_id=uid,server_base_url=f'http://127.0.0.1:{port}',access_token='test',device_id='probe')
    service._load_session_or_raise=lambda:session;service._resolve_kconv_for_conv=lambda *args:None
    service._resolve_kagent_for_conv=lambda *args:None
    monkeypatch.setattr(RuntimeService, '_input_storage_key', lambda *args: None)
    service._resolve_flops_ref_keys=lambda *args:{};service.client_remote=ClientRemote()
    core=ThreadingHTTPServer(('127.0.0.1',0),build_handler(service));ct=threading.Thread(target=core.serve_forever,daemon=True);ct.start()
    refs=[{'key':'conversation_message:fixture:assistant:run','kind':'conversation_message',
           'source':{'conversation_id':'fixture','message_role':'assistant','run_id':'run','encrypted':False}}]
    config=tmp_path/'config.json';config.write_text(json.dumps({'conversations':cids,'refs':refs}))
    try:
        deadline=time.time()+10
        while not probe.started and time.time()<deadline:time.sleep(.01)
        assert probe.started
        env=os.environ.copy();env.pop('ELECTRON_RUN_AS_NODE',None)
        result=subprocess.run(['xvfb-run','-a',str(desktop/'node_modules/.bin/electron'),'--no-sandbox',
          str(desktop/'tests/electronInputPresentation.cjs'),f'http://127.0.0.1:{core.server_port}',session.server_base_url,
          str(config),str(tmp_path),str(root/'FlopsWeb/src/utils/inputPresentation.mjs')],cwd=desktop,env=env,capture_output=True,text=True,timeout=60)
        assert result.returncode==0,result.stdout+result.stderr
        assert 'INPUT_PRESENTATION_PASSED' in result.stdout
        print(result.stdout);print(f'PRESENTATION_HTTP backend={port} core={core.server_port}')
        for mid,cid in cids.items():
            rows=db.get_conn().execute('SELECT payload FROM conversation_inbound WHERE conversation_id=?',(cid,)).fetchall()
            assert len(rows)==1
            stored=json.loads(rows[0][0])
            stored_refs=stored['metadata']['flops_refs'];assert len(stored_refs)==1
            for key,value in refs[0].items():assert stored_refs[0][key]==value
            assert len(stored['metadata']['flops_attachments'])==2
            assert bool(stored['metadata'].get('supersede_suspension')) == (not mid.endswith('busy'))
        assert len(rejected)==2
        for cid in cids.values():assert InputOutbox().list(f'{session.server_base_url}:{uid}:{cid}')==[]
        # Optional artifacts are outside the repository and contain only fixture input.
        artifact=os.environ.get('FLOPS_PRESENTATION_ARTIFACT_DIR')
        if artifact:
            dest=Path(artifact);dest.mkdir(parents=True,exist_ok=True)
            for name in ('presentation.png','presentation-traces.json'):shutil.copyfile(tmp_path/name,dest/name)
    finally:
        core.shutdown();core.server_close();ct.join(timeout=5)
        probe.should_exit=True;thread.join(timeout=10);sock.close()
        assert not thread.is_alive()

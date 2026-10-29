"""Real TCP admission and delivery on an isolated SQLite backup; no agent/LLM."""
import importlib.util
import json
import os
from pathlib import Path
import socket
import sqlite3
import threading
import time
from types import SimpleNamespace
import urllib.request
import uuid

import pytest
import redis
import uvicorn
from fastapi import FastAPI

from agent.conversation_system import durable_input, flops_runner
from agent.conversation_system.data import conversation, inbound, message
from agent.conversation_system.flops_database import FlopsDatabase
from infra import sqlite as sql


@pytest.mark.parametrize('encrypted', [False, True])
def test_sparse_history_post_and_expired_reclaim_http(request, monkeypatch, tmp_path, encrypted):
    import server
    from agent.crypto_system import crypto_context
    key = b'k'*32 if encrypted else None
    uid, cid = 'test-boundary-http', 'test-boundary-http-'+uuid.uuid4().hex
    conversation.save_conversation({'id':cid, 'user_id':uid, 'title':'fixture', 'encrypted':encrypted})
    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    # Reproduce a truncated/edited history with a missing canonical position.
    shape = os.environ.get("FLOPS_DURABLE_HISTORY_SHAPE")
    positions = json.loads(Path(shape).read_text()) if shape else [0, 2]
    for pos in positions:
        row={'_msg_id':f'{cid}-{pos}', '_msg_index':pos, 'conversation_id':cid,
             'user_id':uid, 'role':'user' if pos==0 else 'assistant', 'content':'historical fixture'}
        message.save_message(encrypt_message_for_storage(row,key) if key else row)
    # Back up via SQLite (including WAL), then run all HTTP writes on the backup.
    copy=tmp_path/'http-copy.sqlite'
    with sqlite3.connect(copy) as backup: sql.get_conn().backup(backup)
    monkeypatch.setattr(sql,'DB_PATH',copy)
    monkeypatch.setattr(sql,'_local',threading.local())
    r=redis.Redis(unix_socket_path=request.config._flops_test_redis_socket,decode_responses=True)
    r.set(f'conversation:{uid}:{cid}',json.dumps({'id':cid,'user_id':uid,'encrypted':encrypted}))
    monkeypatch.setattr(server,'redis_client_user',r)
    monkeypatch.setattr(flops_runner.redis_clients,'redis_client_user',r)
    monkeypatch.setattr(server,'runtime',SimpleNamespace(active_run=lambda *a,**k:None))
    monkeypatch.setattr(server,'unwrap_request_keys',lambda **kw:(key,None,None,None))
    monkeypatch.setattr(server,'_resolve_kconv_for_queue',lambda *a:key)
    monkeypatch.setattr(crypto_context,'get_active_kconv',lambda:key)
    monkeypatch.setattr(server,'apply_flowdoc_auth_meta',lambda *a,**kw:None)
    monkeypatch.setattr(server,'apply_client_context_meta',lambda *a,**kw:None)
    monkeypatch.setattr(server._conversation_refs,'prepare_refs',lambda *a:([],{}))
    errors=[]; deliveries=[]
    before=os.environ.get('FLOPS_DURABLE_BEFORE_FILE')
    if before:
        spec=importlib.util.spec_from_file_location('before_delivery',before)
        old=importlib.util.module_from_spec(spec); spec.loader.exec_module(old)
        monkeypatch.setattr(durable_input,'deliver',old.deliver)
    async def drain(*args,**kwargs):
        # Stop at actual production admission, before any LLM or external tool.
        db=FlopsDatabase(r)
        session=SimpleNamespace(messages=db.load_messages(cid,owner_id=uid,keys={'k_conv':key}),meta={})
        run=SimpleNamespace(user_id=uid,conversation_id=cid,chat_run_id='test-http-run',session=session,keys={'k_conv':key})
        try:
            added=flops_runner.FlopsRunner._claim_durable_input(run)
            if added: deliveries.append({'id':added[0]['metadata']['client_msg_id'],'position':added[0]['_msg_index'],'content':added[0]['content']})
            if hasattr(run,'_inbound_heartbeat'): run._inbound_heartbeat.cancel()
            for item in getattr(run,'_inbound_claims',[]): inbound.release(item,state='completed')
        except inbound.Conflict as exc:
            errors.append(str(exc))
    monkeypatch.setattr(server,'_spawn_send_queue_drain_run',drain)
    app=FastAPI()
    for route in server.app.routes:
        if getattr(route,'name','')=='chat_stream': app.add_api_route(route.path,route.endpoint,methods=['POST'])
    app.dependency_overrides[server.get_current_user_id]=lambda:uid
    sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen(128)
    port=sock.getsockname()[1]
    probe=uvicorn.Server(uvicorn.Config(app,log_level='error',lifespan='off'))
    thread=threading.Thread(target=probe.run,kwargs={'sockets':[sock]},daemon=True);thread.start()
    try:
        deadline=time.time()+10
        while not probe.started and time.time()<deadline:time.sleep(.01)
        assert probe.started
        body={'message':'new input after historical truncation','client_msg_id':'http-stable-id'}
        req=urllib.request.Request(f'http://127.0.0.1:{port}/api/conversations/{cid}/chat_v2',
            data=json.dumps(body).encode(),headers={'Content-Type':'application/json'},method='POST')
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=20) as response:
            assert response.status==200
            wire=response.read().decode()
        deadline=time.time()+10
        while not (errors or deliveries) and time.time()<deadline:time.sleep(.01)
        receipt=inbound.get(uid,cid,'http-stable-id')
        if before:
            assert errors and errors[0]=='history changed before input delivery; reload required'
            assert receipt['message_id'] is None
        else:
            assert not errors
            assert receipt['state']=='completed'
            assert deliveries==[{'id':'http-stable-id','position':positions[-1]+1,'content':body['message']}]
        # A stopped process left a real, expired claim. The sweep is independent
        # of encryption keys and cannot lose its payload or permit the old writer.
        durable_input.receive(uid,cid,'crashed-worker',{'role':'user','content':'survived crash'},key)
        old_claim=inbound.claim(uid,cid,client_msg_id='crashed-worker',seconds=.01)
        time.sleep(.02)
        assert (uid,cid) in inbound.ready_conversations()
        assert inbound.get(uid,cid,'crashed-worker')['state']=='pending'
        with pytest.raises(inbound.Conflict): inbound.deliver(old_claim,lambda *_:None)
        reclaimed=inbound.claim(uid,cid,client_msg_id='crashed-worker')
        assert reclaimed['version']>old_claim['version']
        print('BOUNDARY_HTTP_EVIDENCE',json.dumps({'port':port,'encrypted':encrypted,'before':bool(before),
            'request':body,'http':200,'delivery_errors':errors,'deliveries':deliveries,'receipt':receipt,
            'lease_versions':[old_claim['version'],reclaimed['version']],'stale_commit':'rejected',
            'sqlite_copy':str(copy),'canonical_before':len(positions),'tail_position_before':positions[-1]},ensure_ascii=False))
    finally:
        probe.should_exit=True;thread.join(10);sock.close()
        assert not thread.is_alive()

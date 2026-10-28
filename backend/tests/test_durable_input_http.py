"""Real TCP requests to production endpoint functions, isolated storage, no LLM execution."""
from concurrent.futures import ThreadPoolExecutor
import json
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import urllib.request
import uuid

from fastapi import FastAPI
import redis
import uvicorn

from agent.conversation_system.data import conversation, inbound
from infra.sqlite import get_conn


def test_two_devices_duplicate_post_and_legacy_delete_over_real_http(request, monkeypatch):
    import server
    uid='test-input-http-'+uuid.uuid4().hex
    cid=uuid.uuid4().hex
    conversation.save_conversation({'id':cid,'user_id':uid,'title':'input HTTP'})
    r=redis.Redis(unix_socket_path=request.config._flops_test_redis_socket,decode_responses=True)
    r.set(f'conversation:{uid}:{cid}',json.dumps({'id':cid,'user_id':uid,'encrypted':False}))
    monkeypatch.setattr(server,'redis_client_user',r)
    monkeypatch.setattr(server,'runtime',SimpleNamespace(active_run=lambda *a,**kw:None))
    spawn=AsyncMock()
    monkeypatch.setattr(server,'_spawn_send_queue_drain_run',spawn)
    app=FastAPI()
    names={'enqueue_send_message','get_send_queue','delete_send_queue_item_endpoint',
           'cancel_durable_input','get_input_receipt','chat_stream'}
    for route in server.app.routes:
        if getattr(route,'name','') in names:
            app.add_api_route(route.path,route.endpoint,methods=list(route.methods))
    app.dependency_overrides[server.get_current_user_id]=lambda:uid
    sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen(128)
    port=sock.getsockname()[1]
    probe=uvicorn.Server(uvicorn.Config(app,log_level='error',lifespan='off'))
    thread=threading.Thread(target=probe.run,kwargs={'sockets':[sock]},daemon=True)
    thread.start()
    def call(method,path,body=None,device='a'):
        data=None if body is None else json.dumps(body).encode()
        req=urllib.request.Request(f'http://127.0.0.1:{port}/api/conversations/{cid}/{path}',data=data,
            headers={'Content-Type':'application/json','X-Flops-Device-Id':device},method=method)
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=10) as response:
            return json.load(response)
    try:
        deadline=time.time()+10
        while not probe.started and time.time()<deadline:time.sleep(.01)
        assert probe.started
        body={'message':'one logical input','client_msg_id':'same-logical-id'}
        with ThreadPoolExecutor(2) as pool:
            replies=list(pool.map(lambda device:call('POST','send_queue',body,device),['a','b']))
        assert all(reply['protocol']==2 for reply in replies)
        assert replies[0]['receipt']==replies[1]['receipt']
        assert get_conn().execute('SELECT count(*) FROM conversation_inbound WHERE conversation_id=?',(cid,)).fetchone()[0]==1
        old_delete=call('DELETE','send_queue/same-logical-id')
        assert old_delete['removed'] is False
        assert call('GET','inbound/same-logical-id')['receipt']['state']=='pending'
        assert len(call('GET','send_queue')['items'])==1
        assert call('POST','send_queue/same-logical-id/cancel',{})['cancelled']
        assert inbound.get(uid,cid,'same-logical-id')['state']=='cancelled'
        def normal_post(device):
            req=urllib.request.Request(f'http://127.0.0.1:{port}/api/conversations/{cid}/chat_v2',
                data=json.dumps({'message':'ordinary input','client_msg_id':'normal-http'}).encode(),
                headers={'Content-Type':'application/json','X-Flops-Device-Id':device},method='POST')
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=10) as response:
                assert response.headers['X-Flops-Input-Id']=='normal-http'
                frames=[json.loads(line[6:]) for line in response.read().decode().splitlines() if line.startswith('data: ')]
                assert frames[0]['type']=='input_accepted'
                assert frames[-1]['accepted_only'] is True
                return frames[0]['receipt']
        with ThreadPoolExecutor(2) as pool:
            ordinary=list(pool.map(normal_post,['a','b']))
        assert ordinary[0]==ordinary[1]
        assert get_conn().execute('SELECT count(*) FROM conversation_inbound WHERE conversation_id=?',(cid,)).fetchone()[0]==2
        print(f'INPUT_HTTP_PASSED port={port} duplicate=1 legacy_delete=preserved explicit_cancel=retained')
    finally:
        probe.should_exit=True
        thread.join(timeout=10)
        sock.close()
        assert not thread.is_alive()

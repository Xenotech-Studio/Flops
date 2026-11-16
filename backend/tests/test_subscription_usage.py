"""Real authenticated routes and HTTP, isolated Redis from root conftest."""
import base64
import copy
import json
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient

from infra import redis_clients
from agent.llm_system import subscription_usage as usage, codex_api, codex_catalog, codex_oauth as oauth, codex_tokens as store


def jwt(claims):
    return 'fixture.' + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=') + '.fixture'


def token_reply(account, expired=False):
    seconds = -300 if expired else 3600
    return {'access_token': jwt({'exp': int(time.time()) + seconds,
            'https://api.openai.com/auth': {'chatgpt_account_id': account, 'chatgpt_plan_type': 'pro'}}),
            'refresh_token': 'fixture-refresh-' + account, 'expires_in': seconds}


def quota(used=4, seconds=604800, reset=1795192728):
    return {'account_id': 'private-account-do-not-expose', 'email': 'private@example.invalid',
            'plan_type': 'pro', 'credits': {'balance': 'private-credit'},
            'rate_limit': {'primary_window': {'used_percent': used, 'limit_window_seconds': seconds, 'reset_at': reset}}}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv('FLOPS_PUBLIC_BASE_URL', 'http://testserver')
    r=redis.Redis(db=7);r.flushdb()
    monkeypatch.setattr(store, '_redis', lambda: r)
    monkeypatch.setattr(store, '_master_key', lambda: b'U'*32)
    monkeypatch.setattr(redis_clients, 'redis_client_user', r)
    monkeypatch.setattr(usage, 'get_proxy_url', lambda: None)
    clock=SimpleNamespace(now=time.time())
    monkeypatch.setattr(usage, 'time', SimpleNamespace(time=lambda: clock.now, monotonic=time.monotonic, sleep=time.sleep))
    queue=deque();calls=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_): pass
        def do_GET(self):
            calls.append({'method':'GET','path':self.path,'headers':dict(self.headers)})
            status,data,media=queue.popleft()
            if callable(data):data=data()
            self.send_response(status);self.send_header('Content-Type',media);self.end_headers()
            body=data.encode() if isinstance(data,str) else json.dumps(data).encode()
            self.wfile.write(body)
        def do_POST(self):
            calls.append({'method':'POST','path':self.path})
            self.send_response(500);self.end_headers()
    http=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=http.serve_forever,daemon=True);thread.start()
    monkeypatch.setattr(usage,'QUOTA_URL',f'http://127.0.0.1:{http.server_port}/backend-api/wham/usage')
    app=FastAPI();app.include_router(usage.router);app.include_router(codex_api.router)
    client=TestClient(app)
    users=('test-subscription-a','test-subscription-b')
    for uid in users:
        token='fixture-login-'+uid
        r.set('access_token_lookup:'+token,uid)
        r.set('access_token:'+uid+':'+token,'fixture-device')
    def headers(uid=users[0]):
        return {'Authorization':'Bearer fixture-login-'+uid,'X-Flops-Codex-Action':'1','Origin':'http://testserver'}
    def connect(uid=users[0],account='fixture-account-a',expired=False):
        raw,_=store.read(uid,'credentials')
        cred=oauth._credential(token_reply(account,expired))
        assert store.compare_write(uid,{'credentials':raw},{'credentials':(cred,None)})
        return cred
    def enqueue(data=None,status=200,media='application/json'):
        queue.append((status,quota() if data is None else data,media))
    def get(uid=users[0],suffix=''):
        return client.get('/api/user/subscription-usage'+suffix,headers=headers(uid))
    def advance(seconds=61):clock.now+=seconds
    yield SimpleNamespace(**locals())
    client.close();http.shutdown();http.server_close();thread.join(timeout=2)


def test_real_auth_unconnected_siwc_and_cross_user_query_ignored(env):
    e=env
    assert e.client.get('/api/user/subscription-usage').status_code==401
    assert e.client.get('/api/user/subscription-usage',headers={'Authorization':'Bearer wrong'}).status_code==403
    e.r.set('siwc_tokens:'+e.users[0],'fixture-no-codex')
    e.connect(e.users[1],'fixture-b')
    assert e.get(suffix='?user_id='+e.users[1]).json()=={'subscriptions':[]}
    assert not e.calls


def test_weekly_route_real_headers_proxy_identity_and_no_leaks(env,caplog):
    e=env;e.connect();e.enqueue()
    response=e.get();assert response.status_code==200
    assert response.headers['cache-control']=='no-store'
    item=response.json()['subscriptions'][0]
    assert item=={'provider':'codex','label':'Codex','status':'ok','queried_at':int(e.clock.now),'stale':False,
        'windows':[{'kind':'weekly','window_seconds':604800,'used_percent':4.,'remaining_percent':96.,'resets_at':1795192728}]}
    req=e.calls[0];assert req['method']=='GET' and req['path']=='/backend-api/wham/usage'
    assert req['headers']['User-Agent'].startswith('Flops/') and req['headers']['originator']=='flops'
    assert 'Cookie' not in req['headers']
    assert req['headers']['chatgpt-account-id']=='fixture-account-a'
    assert e.get().json()==response.json() and len(e.calls)==1
    for secret in ('account_id','email','access_token','refresh_token','private','fixture-account','Authorization'):
        assert secret not in response.text+caplog.text
    assert b'private' not in e.r.get(store.key(e.users[0],usage.CACHE_KIND))


@pytest.mark.parametrize('used,expected',[(0,0),(100,100),(12.25,12.25),(None,None),('0',None),(-1,None),(101,None),(True,None),(float('nan'),None),(float('inf'),None)])
def test_normalize_preserves_unknown_and_valid_zero(used,expected):
    out=usage.normalize_quota(quota(used),123)
    w=out['windows'][0]
    assert w['used_percent']==expected
    assert w['remaining_percent']==(100-expected if expected is not None else None)
    assert out['status']==('ok' if expected is not None else 'unknown')


def test_secondary_is_not_assumed_weekly_and_missing_duration_not_invented():
    raw={'rate_limit':{'primary_window':{'used_percent':0,'limit_window_seconds':18000},
        'secondary_window':{'used_percent':50,'limit_window_seconds':3600,'reset_at':False}},
        'code_review_rate_limit':{'primary_window':{'used_percent':99,'limit_window_seconds':604800}}}
    out=usage.normalize_quota(raw,123)
    assert [w['kind'] for w in out['windows']]==['primary','secondary']
    assert all(w['resets_at'] is None for w in out['windows'])
    raw['rate_limit']['secondary_window']['limit_window_seconds']=604800
    assert usage.normalize_quota(raw,123)['windows'][1]['kind']=='weekly'
    for duration in (None,0,True,-1,'604800'):
        raw['rate_limit']={'primary_window':{'used_percent':0,'limit_window_seconds':duration}}
        assert usage.normalize_quota(raw,123)['windows']==[]


def test_missing_fields_unknown_http_failure_error_and_cached_backoff(env):
    e=env;e.connect();e.enqueue({'rate_limit':{'primary_window':{'limit_window_seconds':604800}}})
    v=e.get().json()['subscriptions'][0]
    assert v['status']=='unknown' and v['queried_at']==int(e.clock.now)
    assert v['windows'][0]['used_percent'] is None and not v['stale']
    e.advance();e.enqueue({'error':{'message':'private-token-never-return'}},429)
    v=e.get().json()['subscriptions'][0]
    assert v=={'provider':'codex','label':'Codex','status':'error','queried_at':None,'stale':False,'windows':[]}
    assert e.get().json()['subscriptions'][0]==v and len(e.calls)==2


def test_failure_keeps_last_success_timestamp_with_explicit_stale(env):
    e=env;e.connect();e.enqueue();first=e.get().json()['subscriptions'][0]
    e.advance();e.enqueue('bad-json',200)
    failed=e.get().json()['subscriptions'][0]
    assert failed=={**first,'status':'error','stale':True}
    assert e.get().json()['subscriptions'][0]==failed and len(e.calls)==2
    e.advance();e.enqueue(quota(9));fresh=e.get().json()['subscriptions'][0]
    assert fresh['windows'][0]['remaining_percent']==91 and fresh['queried_at']>first['queried_at'] and not fresh['stale']
    e.advance(usage.MAX_STALE_SECONDS+1);e.enqueue({},503)
    expired=e.get().json()['subscriptions'][0]
    assert expired['status']=='error' and expired['windows']==[] and expired['queried_at'] is None


def test_concurrent_cold_queries_singleflight_and_tenant_isolation(env):
    e=env;e.connect();e.connect(e.users[1],'fixture-account-b')
    entered=threading.Event();release=threading.Event()
    def slow():entered.set();assert release.wait(3);return quota(7)
    e.enqueue(slow)
    with ThreadPoolExecutor(max_workers=10) as pool:
        jobs=[pool.submit(e.get) for _ in range(8)]
        assert entered.wait(2)
        e.enqueue(quota(20));other=e.get(e.users[1]).json()['subscriptions'][0]
        assert other['windows'][0]['remaining_percent']==80
        release.set();results=[j.result(timeout=5).json() for j in jobs]
    assert all(v==results[0] for v in results)
    assert len(e.calls)==2 and results[0]['subscriptions'][0]['windows'][0]['remaining_percent']==93
    assert {x['headers']['chatgpt-account-id'] for x in e.calls}=={'fixture-account-a','fixture-account-b'}


def test_warm_concurrent_reader_gets_stale_without_duplicate_fetch(env):
    e=env;e.connect();e.enqueue();first=e.get().json()['subscriptions'][0];e.advance()
    entered=threading.Event();release=threading.Event()
    def slow():entered.set();assert release.wait(3);return quota(10)
    e.enqueue(slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(e.get);assert entered.wait(2)
        stale=e.get().json()['subscriptions'][0]
        assert stale=={**first,'status':'unknown','stale':True}
        release.set();assert future.result(timeout=3).json()['subscriptions'][0]['status']=='ok'
    assert len(e.calls)==2


def test_disconnect_route_clears_cache_reconnect_cannot_inherit_it(env):
    e=env;e.connect();e.enqueue();e.get()
    assert e.r.exists(store.key(e.users[0],usage.CACHE_KIND))
    assert e.client.post('/api/user/codex/disconnect',headers=e.headers()).json()['connected'] is False
    assert not e.r.exists(store.key(e.users[0],usage.CACHE_KIND))
    assert e.get().json()=={'subscriptions':[]} and len(e.calls)==1
    e.connect(account='fixture-new-account');e.enqueue(quota(80))
    assert e.get().json()['subscriptions'][0]['windows'][0]['remaining_percent']==20
    assert e.calls[-1]['headers']['chatgpt-account-id']=='fixture-new-account'


def test_inflight_old_account_response_cannot_replace_reconnected_pool(env):
    e=env;e.connect();entered=threading.Event();release=threading.Event()
    def slow():entered.set();assert release.wait(3);return quota(99)
    e.enqueue(slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old=pool.submit(e.get);assert entered.wait(2)
        oauth.disconnect(e.users[0]);e.connect(account='fixture-new-account')
        e.enqueue(quota(2));new=e.get().json();release.set()
        assert old.result(timeout=3).json()=={'subscriptions':[]}
    assert e.get().json()==new and new['subscriptions'][0]['windows'][0]['remaining_percent']==98
    assert len(e.calls)==2


def test_replaced_credential_without_explicit_invalidation_cannot_use_cached_pool(env):
    e=env;e.connect();e.enqueue();e.get()
    # Also covers catalog refresh / access-token rotation invalidating the binding.
    e.connect(account='fixture-replacement');e.enqueue(quota(33))
    assert e.get().json()['subscriptions'][0]['windows'][0]['remaining_percent']==67
    assert len(e.calls)==2


def test_query_uses_existing_serial_refresh_manager(env,monkeypatch):
    e=env;e.connect(expired=True);posted=[]
    def refresh_post(path,body,**kw):
        assert path=='/oauth/token' and body['grant_type']=='refresh_token'
        posted.append(path);return 200,token_reply('fixture-account-a'),0
    monkeypatch.setattr(oauth,'_post',refresh_post)
    e.enqueue()
    assert e.get().json()['subscriptions'][0]['status']=='ok'
    assert posted==['/oauth/token'] and len(e.calls)==1
    _,cred=store.read(e.users[0],'credentials');assert not cred.get('refreshing')


def test_authentication_change_clears_usage_on_browser_exchange(env,monkeypatch):
    e=env;e.connect();e.enqueue();e.get()
    pending=oauth.start_browser(e.users[0]);sid=pending['pending']['session_id']
    _,p=store.read(e.users[0],'pending')
    def exchange(path,payload,**kw):
        data=token_reply('fixture-new-browser')
        data['id_token']=jwt({'iss':oauth.ISSUER,'aud':oauth.CLIENT_ID,'nonce':p['nonce'],'exp':int(time.time())+3600})
        return 200,data,0
    monkeypatch.setattr(oauth,'_post',exchange)
    from urllib.parse import urlencode
    callback=oauth.BROWSER_CALLBACK+'?'+urlencode({'state':p['oauth_state'],'code':'fixture-new-code'})
    assert oauth.complete_browser(e.users[0],sid,callback)['connected']
    assert not e.r.exists(store.key(e.users[0],usage.CACHE_KIND))
    e.enqueue(quota(65));assert e.get().json()['subscriptions'][0]['windows'][0]['remaining_percent']==35


def test_real_server_route_registered():
    import server
    route=next(route for route in server.app.routes if getattr(route,'path',None)=='/api/user/subscription-usage')
    assert route.endpoint is usage.subscription_usage

"""Real HTTP + Redis + FastAPI contracts, all inside the root test sandbox."""
import base64
import hashlib
import json
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import redis
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient

from agent.llm_system import codex_api as api, codex_oauth as oauth, codex_tokens as store
from subsystems.auth_system.current_user import get_current_user_id


def jwt(claims):
    return 'fixture.' + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=') + '.fixture'


def token_reply(refresh='fixture-refresh-1', expires=3600):
    return {'access_token': jwt({'exp': int(time.time()) + expires,
            'https://api.openai.com/auth': {'chatgpt_plan_type': 'plus'}}),
            'refresh_token': refresh, 'expires_in': expires,
            'id_token': jwt({'email': 'fixture@example.invalid', 'sub': 'private-fixture'})}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("FLOPS_PUBLIC_BASE_URL", "http://testserver")
    r = redis.Redis(db=7)
    r.flushdb()
    monkeypatch.setattr(store, '_redis', lambda: r)
    monkeypatch.setattr(store, '_master_key', lambda: b'T' * 32)
    monkeypatch.setattr(oauth, 'get_proxy_url', lambda: None)
    monkeypatch.setattr(api.codex_catalog, 'cached_models', lambda uid: [{'slug':'fixture-model'}])
    clock = SimpleNamespace(now=time.time())
    monkeypatch.setattr(oauth, 'time', SimpleNamespace(time=lambda: clock.now))
    pending = deque()
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_POST(self):
            body = self.rfile.read(int(self.headers['Content-Length'])).decode()
            payload = json.loads(body) if self.headers['Content-Type'].startswith('application/json') else {k: v[0] for k,v in parse_qs(body).items()}
            calls.append((self.path, payload, dict(self.headers)))
            status, data, extra = pending.popleft()
            if callable(data):
                data = data()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            for k,v in extra.items(): self.send_header(k,v)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(oauth, 'ISSUER', f'http://127.0.0.1:{server.server_port}')
    app = FastAPI()
    app.include_router(api.router)
    def fixture_user(x_fixture_user: str = Header(default='test-codex-a')):
        return x_fixture_user
    app.dependency_overrides[get_current_user_id] = fixture_user
    client = TestClient(app, headers={'X-Flops-Codex-Action': '1', 'Origin': 'http://testserver'})
    def enqueue(data, code=200, **headers): pending.append((code, data, headers))
    def start(user='test-codex-a'):
        enqueue({'device_auth_id': 'private-device', 'user_code': 'ABCD-EFGH', 'interval': '5'})
        v = oauth.start(user)
        return v['pending']['session_id']
    def advance(n=6): clock.now += n
    def connect(user='test-codex-a'):
        sid=start(user);advance()
        enqueue({'authorization_code':'private-code', 'code_verifier':'private-verifier'})
        enqueue(token_reply())
        return oauth.poll(user,sid)
    yield SimpleNamespace(**locals())
    client.close();server.shutdown();server.server_close();thread.join(timeout=2)


def test_real_routes_pending_success_and_no_secret_leaks(env, caplog):
    e=env
    e.enqueue({'device_auth_id': 'private-device', 'usercode': 'ABCD-EFGH', 'interval': 5})
    out=e.client.post('/api/user/codex/device/start'); assert out.status_code==200
    sid=out.json()['pending']['session_id']
    assert out.headers['cache-control']=='no-store'
    assert e.client.post('/api/user/codex/device/start').json()['pending']['session_id']==sid
    assert len(e.calls)==1
    e.advance();e.enqueue({},403)
    assert e.client.post('/api/user/codex/device/poll',json={'session_id':sid}).json()['pending']['state']=='pending'
    e.advance();e.enqueue({'authorization_code':'private-code','code_verifier':'private-verifier'})
    e.enqueue(token_reply())
    result=e.client.post('/api/user/codex/device/poll',json={'session_id':sid})
    assert result.json()['connected'] and result.json()['plan']=='plus'
    assert result.json()['display_name']=='f***@example.invalid'
    assert e.calls[-1][1]['redirect_uri']==oauth.DEVICE_CALLBACK
    assert e.calls[-1][1]['client_id']==oauth.CLIENT_ID
    assert e.calls[-1][2]['User-Agent'].startswith('Flops/')
    assert e.calls[-1][2]['originator']=='flops'
    assert 'Cookie' not in e.calls[-1][2]
    replay=e.client.post('/api/user/codex/device/poll',json={'session_id':sid})
    assert replay.json()['connected'] and len(e.calls)==4
    public=result.text+caplog.text+repr(list(e.r.scan_iter()))
    encrypted=b''.join(e.r.get(k) for k in e.r.scan_iter())
    for secret in ['private-device','private-code','private-verifier','fixture-refresh-1','private-fixture','fixture@example.invalid','access_token','id_token']:
        assert secret not in public
        assert secret.encode() not in encrypted


def test_slow_down_pending_expiry_denial(env):
    e=env;sid=e.start();e.advance();e.enqueue({'error':'slow_down'},400)
    v=oauth.poll('test-codex-a',sid);assert v['pending']['poll_after']==10
    e.advance(5);oauth.poll('test-codex-a',sid);assert len(e.calls)==2
    e.advance(6);e.enqueue({'error':'access_denied'},403)
    assert oauth.poll('test-codex-a',sid)['pending']['state']=='denied'
    sid=e.start();e.advance(901)
    assert oauth.poll('test-codex-a',sid)['pending']['state']=='expired'
    assert len(e.calls)==4


def test_cross_user_csrf_and_encryption_aad(env):
    e=env;sid=e.start()
    assert e.client.post('/api/user/codex/device/poll',json={'session_id':sid},headers={'X-Fixture-User':'test-codex-b'}).status_code==404
    for headers in [{'Origin':'https://evil.invalid'}, {'Origin':'null'}, {'X-Flops-Codex-Action':''}, {'Sec-Fetch-Site':'cross-site'}]:
        assert e.client.post('/api/user/codex/device/start',headers=headers).status_code==403
    raw,_=store.read('test-codex-a','pending')
    e.r.set(store.key('test-codex-b','pending'),raw)
    with pytest.raises(store.CodexError,match='secure_storage_unavailable'):store.read('test-codex-b','pending')


def test_cancel_and_disconnect_do_not_resurrect_inflight(env):
    e=env;sid=e.start();e.advance();entered=threading.Event();resume=threading.Event()
    def blocked():
        entered.set();assert resume.wait(3)
        return token_reply()
    e.enqueue({'authorization_code':'private-code','code_verifier':'private-verifier'});e.enqueue(blocked)
    with ThreadPoolExecutor() as pool:
        task=pool.submit(oauth.poll,'test-codex-a',sid);assert entered.wait(3)
        oauth.disconnect('test-codex-a');resume.set()
        with pytest.raises(store.CodexError):task.result(timeout=3)
    assert not oauth.status('test-codex-a')['connected']
    sid=e.start();oauth.cancel('test-codex-a',sid)
    assert oauth.poll('test-codex-a',sid)['pending']['state']=='cancelled'
    assert len(e.calls)==4


def test_refresh_single_holder_cas_and_rotation(env):
    e=env;e.connect();e.advance(4000)
    entered=threading.Event();resume=threading.Event()
    def blocked():
        entered.set();assert resume.wait(3)
        return token_reply('fixture-refresh-2')
    e.enqueue(blocked)
    with ThreadPoolExecutor() as pool:
        task=pool.submit(oauth.refresh,'test-codex-a');assert entered.wait(3)
        with pytest.raises(store.CodexError,match='operation_in_progress'):oauth.refresh('test-codex-a')
        resume.set();assert task.result(timeout=3)['connected']
    _,cred=store.read('test-codex-a','credentials');assert cred['refresh_token']=='fixture-refresh-2'
    assert len(e.calls)==4
    oauth.refresh('test-codex-a');assert len(e.calls)==4
    e.advance(4000);e.enqueue({'error':'invalid_grant','error_description':'private-token-echo'},400)
    v=oauth.refresh('test-codex-a');assert v['needs_reauth'] and not v['connected']
    with pytest.raises(store.CodexError,match='reconnect_required'):oauth.refresh('test-codex-a')
    _,cred=store.read('test-codex-a','credentials');assert 'refresh_token' not in cred


def test_crash_marker_no_reuse_and_siwc_unchanged(env):
    e=env;e.r.set('user_siwc_tokens:test-codex-a',b'fixture-siwc')
    e.connect();raw,cred=store.read('test-codex-a','credentials')
    cred['refreshing']=True
    assert store.compare_write('test-codex-a',{'credentials':raw},{'credentials':(cred,None)})
    assert oauth.status('test-codex-a')['needs_reauth']
    with pytest.raises(store.CodexError,match='refresh_interrupted'):oauth.refresh('test-codex-a')
    oauth.disconnect('test-codex-a')
    assert e.r.get('user_siwc_tokens:test-codex-a')==b'fixture-siwc'


def test_duplicate_start_lease_and_release_owner(env):
    e=env
    with store.locked('test-codex-a'):
        with pytest.raises(store.CodexError,match='operation_in_progress'):oauth.start('test-codex-a')
        e.r.set(store.key('test-codex-a','lock'),b'another-owner',ex=20)
    assert e.r.get(store.key('test-codex-a','lock'))==b'another-owner'
    assert not e.calls


def test_pkce_mismatch_is_terminal_without_exchange(env):
    e=env;sid=e.start();e.advance()
    e.enqueue({'authorization_code':'private-code','code_verifier':'private-verifier','code_challenge':'mismatch'})
    out=oauth.poll('test-codex-a',sid)
    assert out['pending']['state']=='failed' and not out['connected']
    assert len(e.calls)==2


def test_canonical_origin_behind_existing_host_rewriting_proxy(env, monkeypatch):
    monkeypatch.setenv("FLOPS_PUBLIC_BASE_URL", "https://flops.example.invalid")
    good={"Host":"127.0.0.1:9994","Origin":"https://flops.example.invalid"}
    assert env.client.get('/api/user/codex/status',headers=good).status_code==200
    for origin in ('http://flops.example.invalid','https://evil.invalid','https://flops.example.invalid.evil.invalid','null'):
        assert env.client.get('/api/user/codex/status',headers={**good,'Origin':origin}).status_code==403
    assert env.client.get('/api/user/codex/status',headers={**good,'Origin':'https://evil.invalid','X-Forwarded-Host':'flops.example.invalid'}).status_code==403


def browser_start(e, user='test-codex-a'):
    response = e.client.post('/api/user/codex/browser/start', headers={'X-Fixture-User': user})
    assert response.status_code == 200
    pending = response.json()['pending']
    params = {k: v[0] for k, v in parse_qs(urlsplit(pending['authorization_url']).query).items()}
    return pending, params


def browser_reply(e, params, **claims):
    reply = token_reply()
    reply['id_token'] = jwt({'iss': oauth.ISSUER, 'aud': oauth.CLIENT_ID, 'nonce': params['nonce'],
                             'exp': int(e.clock.now) + 3600, 'email': 'fixture@example.invalid', **claims})
    return reply


def browser_complete(e, p, params, **query):
    return e.client.post('/api/user/codex/browser/complete', json={
        'session_id': p['session_id'],
        'callback_url': oauth.BROWSER_CALLBACK + '?' + urlencode({'state': params['state'], 'code': 'private-browser-code', **query})})


def test_browser_paste_real_http_success_idempotent_start_replay_and_secrets(env, caplog):
    e = env
    e.r.set('user_siwc_tokens:test-codex-a', b'fixture-siwc-untouched')
    p, params = browser_start(e)
    assert p['flow'] == 'browser' and len(p['session_id']) == 32
    assert params['response_type'] == 'code' and params['code_challenge_method'] == 'S256'
    assert params['redirect_uri'] == 'http://localhost:1455/auth/callback'
    assert params['client_id'] == oauth.CLIENT_ID and params['scope'] == oauth.BROWSER_SCOPES
    assert params['originator'] == 'flops'
    assert params['id_token_add_organizations'] == params['codex_cli_simplified_flow'] == 'true'
    assert 'code_verifier' not in params and 'poll_after' not in p and 'user_code' not in p
    assert browser_start(e)[0] == p and not e.calls  # No device endpoint / listener needed.
    _, stored = store.read('test-codex-a', 'pending')
    assert params['code_challenge'] == base64.urlsafe_b64encode(hashlib.sha256(stored['code_verifier'].encode()).digest()).decode().rstrip('=')
    assert 43 <= len(stored['code_verifier']) <= 128
    e.enqueue(browser_reply(e, params))
    response = browser_complete(e, p, params)
    assert response.status_code == 200 and response.json()['connected']
    assert response.json()['pending']['state'] == 'completed'
    assert response.headers['cache-control'] == 'no-store'
    assert len(e.calls) == 1 and e.calls[0][0] == '/oauth/token'
    assert e.calls[0][1] == {'grant_type': 'authorization_code', 'client_id': oauth.CLIENT_ID,
                            'redirect_uri': oauth.BROWSER_CALLBACK, 'code': 'private-browser-code',
                            'code_verifier': stored['code_verifier']}
    assert e.calls[0][2]['User-Agent'].startswith('Flops/') and e.calls[0][2]['originator'] == 'flops'
    assert 'Cookie' not in e.calls[0][2]
    assert browser_complete(e, p, params).status_code == 409 and len(e.calls) == 1
    _, done = store.read('test-codex-a', 'pending')
    assert not {'nonce', 'oauth_state', 'code_verifier', 'authorization_url'} & done.keys()
    encoded = b''.join(e.r.get(k) for k in e.r.scan_iter())
    for secret in [stored['code_verifier'], params['state'], params['nonce'], 'private-browser-code', 'fixture-refresh-1']:
        assert secret not in response.text + caplog.text
        assert secret.encode() not in encoded
    assert e.r.get('user_siwc_tokens:test-codex-a') == b'fixture-siwc-untouched'


@pytest.mark.parametrize('url', [
    'https://localhost:1455/auth/callback', 'http://127.0.0.1:1455/auth/callback',
    'http://localhost:1456/auth/callback', 'http://localhost:1455/wrong',
    'http://localhost:1455/auth/callback/', 'http://localhost:1455.evil.invalid/auth/callback',
    'http://localhost:1455@evil.invalid/auth/callback', 'http://user@localhost:1455/auth/callback',
    'http://[::1]:1455/auth/callback', 'file:///auth/callback',
    'http://localhost:1455/auth/callback#code=private',
    'http://local\nhost:1455/auth/callback', 'http://localhost:1455\\@evil.invalid/auth/callback',
])
def test_browser_rejects_callback_urls_without_network(env, url):
    p, params = browser_start(env)
    response = env.client.post('/api/user/codex/browser/complete', json={
        'session_id': p['session_id'], 'callback_url': url + '?' + urlencode({'state': params['state'], 'code': 'private-code'})})
    assert response.status_code == 400 and not env.calls
    assert 'private-code' not in response.text
    assert oauth.status('test-codex-a')['pending']['state'] == 'pending'


def test_browser_cross_user_wrong_state_duplicate_params_and_bad_body(env):
    e = env; p, params = browser_start(e)
    body = {'session_id': p['session_id'], 'callback_url': oauth.BROWSER_CALLBACK + '?' + urlencode({'state': params['state'], 'code': 'private-code'})}
    assert e.client.post('/api/user/codex/browser/complete', json=body, headers={'X-Fixture-User': 'test-codex-b'}).status_code == 404
    assert browser_complete(e, p, params, state='different-state').json()['detail'] == 'callback_state_mismatch'
    assert browser_complete(e, p, params, iss='https://evil.invalid').json()['detail'] == 'callback_issuer_mismatch'
    assert browser_complete(e, p, params, nonce='different-nonce').json()['detail'] == 'callback_nonce_mismatch'
    for suffix in ('&state=duplicate', '&code=second', '&extra=%ZZ', '&error=access_denied', '&extra=%FF'):
        assert e.client.post('/api/user/codex/browser/complete', json={**body, 'callback_url': body['callback_url'] + suffix}).status_code == 400
    for invalid in ([], {}, {'session_id': 'private-code', 'callback_url': 1}, {**body, 'callback_url': 'private-code' * 2000}):
        response = e.client.post('/api/user/codex/browser/complete', json=invalid)
        assert response.status_code == 400 and 'private-code' not in response.text
    assert e.client.post('/api/user/codex/browser/complete', json=body, headers={'Origin': 'https://evil.invalid'}).status_code == 403
    assert e.client.post('/api/user/codex/browser/complete', json=body, headers={'X-Flops-Codex-Action': ''}).status_code == 403
    assert not e.calls
    assert e.client.post('/api/user/codex/device/poll', json={'session_id': p['session_id']}).json()['detail'] == 'session_flow_mismatch'


def test_browser_errors_expiry_cancel_replace_and_no_old_code_retry(env):
    e = env; sid = e.start()
    p, params = browser_start(e)  # Safely replaces optional device pending.
    assert p['session_id'] != sid
    assert e.client.post('/api/user/codex/device/poll', json={'session_id': sid}).status_code == 404
    denied = browser_complete(e, p, params, code='', error='access_denied', error_description='private-auth-echo', error_uri='https://evil.invalid')
    assert denied.json()['pending']['state'] == 'denied' and 'private-auth-echo' not in denied.text
    assert browser_complete(e, p, params).status_code == 409
    p, params = browser_start(e); e.advance(901)
    assert browser_complete(e, p, params).status_code == 410
    p, params = browser_start(e)
    assert e.client.post('/api/user/codex/browser/cancel', json={'session_id': p['session_id']}).json()['pending']['state'] == 'cancelled'
    assert browser_complete(e, p, params).status_code == 409
    p, params = browser_start(e); e.enqueue({'error': 'invalid_grant', 'error_description': 'private-token-echo'}, 400)
    response = browser_complete(e, p, params)
    assert response.json()['detail'] == 'token_exchange_failed' and 'private-token-echo' not in response.text
    assert browser_complete(e, p, params).status_code == 409 and len(e.calls) == 2
    assert not oauth.status('test-codex-a')['connected']


@pytest.mark.parametrize('claims', [{'nonce': 'different'}, {'nonce': None}, {'iss': 'https://evil.invalid'}, {'aud': 'other-client'}, {'azp': 'other-client'}, {'exp': 1}])
def test_browser_oidc_attempt_binding(env, claims):
    p, params = browser_start(env); env.enqueue(browser_reply(env, params, **claims))
    assert browser_complete(env, p, params).json()['detail'] == 'invalid_identity_response'
    assert not oauth.status('test-codex-a')['connected']
    assert browser_complete(env, p, params).status_code == 409 and len(env.calls) == 1


@pytest.mark.parametrize('action', ['cancel', 'disconnect', 'credentials_changed'])
def test_browser_exchange_cas_cancel_disconnect_and_duplicate_completion(env, action):
    e = env; p, params = browser_start(e)
    entered = threading.Event(); resume = threading.Event()
    def blocked():
        entered.set(); assert resume.wait(3)
        return browser_reply(e, params)
    e.enqueue(blocked)
    with ThreadPoolExecutor() as pool:
        task = pool.submit(browser_complete, e, p, params)
        assert entered.wait(3)
        assert browser_complete(e, p, params).json()['detail'] == 'operation_in_progress'
        if action == 'cancel': oauth.cancel('test-codex-a', p['session_id'])
        elif action == 'disconnect': oauth.disconnect('test-codex-a')
        else:
            assert store.compare_write('test-codex-a', {'credentials': None}, {'credentials': ({'needs_reauth': True, 'error': 'fixture-newer-record'}, None)})
        resume.set(); assert task.result(timeout=3).status_code == 409
    assert not oauth.status('test-codex-a')['connected'] and len(e.calls) == 1
    if action == 'credentials_changed':
        assert store.read('test-codex-a', 'credentials')[1]['error'] == 'fixture-newer-record'


def test_browser_cancel_between_pending_cas_and_read_never_adopt_cancelled_record(env, monkeypatch):
    e = env; p, params = browser_start(e)
    original = store.compare_write
    def cancelling(uid, expected, changes):
        result = original(uid, expected, changes)
        if result and (changes.get('pending', ({},))[0] or {}).get('state') == 'exchanging':
            oauth.cancel(uid, p['session_id'])
        return result
    monkeypatch.setattr(store, 'compare_write', cancelling)
    assert browser_complete(e, p, params).status_code == 409
    assert oauth.status('test-codex-a')['pending']['state'] == 'cancelled'
    assert not e.calls

"""Dialog cancellation is state- and tenant-scoped; no upstream OAuth calls."""
import json

import pytest
import redis
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient

from agent.llm_system import siwc_api as api, siwc_tokens as tokens
from subsystems.auth_system.current_user import get_current_user_id


@pytest.fixture
def env(monkeypatch):
    r = redis.Redis(db=7)
    r.flushdb()
    monkeypatch.setattr(tokens, '_redis', lambda: r)
    def no_network(*args, **kwargs):
        raise AssertionError('cancel must not contact OAuth or inference')
    monkeypatch.setattr(tokens, '_token_request', no_network)
    monkeypatch.setattr(tokens, 'fetch_models', no_network)
    app = FastAPI()
    app.include_router(api.router)
    def fixture_user(x_fixture_user: str = Header(default='test-dialog-a')):
        return x_fixture_user
    app.dependency_overrides[get_current_user_id] = fixture_user
    with TestClient(app) as client:
        yield r, client


def test_close_cancels_only_its_state_and_keeps_account_and_other_pending(env, caplog):
    r, client = env
    first = tokens.start_authorization('test-dialog-a')
    second = tokens.start_authorization('test-dialog-a')
    token_key = tokens._key('test-dialog-a')
    original = b'{"refresh_token":"fixture-must-not-be-returned","models":[]}'
    r.set(token_key, original)
    other_key = tokens._pending_key('test-dialog-b', first['state'])
    other = json.dumps({'state':first['state'],'code_verifier':'fixture-other-verifier'}).encode()
    r.set(other_key, other)
    result = client.post('/api/user/siwc/cancel', json={'state':first['state']})
    assert result.status_code == 200 and result.json() == {'cancelled':True}
    assert r.get(tokens._pending_key('test-dialog-a', first['state'])) is None
    assert r.get(tokens._pending_key('test-dialog-a', second['state'])) is not None
    assert r.get(other_key) == other
    assert r.get(token_key) == original
    assert client.post('/api/user/siwc/cancel', json={'state':first['state']}).json() == {'cancelled':False}
    with pytest.raises(tokens.SiwcError, match='没找到'):
        tokens.complete_authorization('test-dialog-a',f"{tokens.REDIRECT_URI}?code=fixture-unused&state={first['state']}")
    assert 'fixture-must-not-be-returned' not in result.text + caplog.text
    assert 'fixture-other-verifier' not in result.text + caplog.text
    assert first['state'] not in result.text


def test_cancel_requires_current_user_and_cannot_target_another_tenant(env):
    r, client = env
    pending = tokens.start_authorization('test-dialog-a')
    response = client.post('/api/user/siwc/cancel', json={'state':pending['state'],'user_id':'test-dialog-a'}, headers={'X-Fixture-User':'test-dialog-b'})
    assert response.json() == {'cancelled':False}
    assert r.get(tokens._pending_key('test-dialog-a', pending['state'])) is not None
    client.app.dependency_overrides.clear()
    assert client.post('/api/user/siwc/cancel',json={'state':pending['state']}).status_code == 401


@pytest.mark.parametrize('state',[None,True,1,'','x','*'*32,'x'*129,'../another/state','状态'*16])
def test_invalid_state_never_selects_pending_keys(env,state):
    r, client = env
    r.set('user_siwc_pending:test-dialog-a:keep',b'fixture')
    result=client.post('/api/user/siwc/cancel',json={'state':state})
    assert result.status_code==400
    assert result.json()['detail']=='invalid_authorization_state'
    assert r.get('user_siwc_pending:test-dialog-a:keep')==b'fixture'


def test_unknown_or_completed_state_is_idempotent_and_no_disconnect(env):
    r,client=env
    result=client.post('/api/user/siwc/cancel',json={'state':'fixture-finished-state-0000000'})
    assert result.status_code==200 and result.json()=={'cancelled':False}
    assert not list(r.scan_iter())

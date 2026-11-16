"""Exercise the real router/auth with isolated Redis and an in-memory upstream."""
import json
from types import SimpleNamespace

import httpx
import pytest
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent.tools.flowdoc import api
from infra import redis_clients


URL = "/api/flowdoc/tx/items/batch-delete"


@pytest.fixture
def proxy(monkeypatch):
    import config

    # Root conftest redirects every Redis connection to its private Unix socket.
    users = redis.Redis(db=7)
    for uid in ("batch-owner", "batch-other"):
        users.set(f"access_token:{uid}:{uid}-fixture", "isolated fixture")
    monkeypatch.setattr(redis_clients, "redis_client_user", users)
    monkeypatch.setattr(config, "FLOWDOC_API_BASE_URL", "https://flowdoc.invalid", raising=False)
    calls = []
    state = SimpleNamespace(status=200, body={
        "success": True, "deleted_ids": ["child", "parent"], "deleted_root_ids": ["parent"],
    }, failure=None)

    def respond(request):
        calls.append(request)
        if state.failure:
            raise state.failure
        return httpx.Response(state.status, json=state.body)

    real_client = httpx.AsyncClient

    def upstream_client(**kwargs):
        assert kwargs["trust_env"] is False
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(api.httpx, "AsyncClient", upstream_client)
    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, calls=calls, state=state, app=app)
    users.close()


@pytest.mark.parametrize("conversation_id", [None, "", "conversation-fixture"])
def test_batch_is_one_upstream_request_with_complete_result(proxy, conversation_id):
    # Keep duplicates/overlapping selections intact: only FlowDoc can coalesce.
    body = b'{"item_ids":["child","parent","child"]}'
    params = {} if conversation_id is None else {"conversation_id": conversation_id}
    response = proxy.client.post(URL, params=params, content=body, headers={
        "Authorization": "Bearer batch-owner-fixture", "Content-Type": "application/json",
        "X-Flops-Device-Id": "batch-fixture-device",
    })
    assert response.status_code == 200
    assert response.json() == proxy.state.body
    assert len(proxy.calls) == 1
    request = proxy.calls[0]
    assert str(request.url) == "https://flowdoc.invalid/api/tree/items/batch-delete"
    assert request.method == "POST" and request.content == body
    assert request.headers["authorization"] == "Bearer batch-owner-fixture"
    assert request.headers["x-flops-device-id"] == "batch-fixture-device"
    route = next(r for r in proxy.app.routes if r.path == URL)
    assert route.endpoint is api.flowdoc_batch_delete_proxy


@pytest.mark.parametrize("status,body", [
    (400, {"error": "Cannot delete a root folder"}),
    (404, {"success": False, "error": "Item not found"}),
    (409, {"error": "Tree or permissions changed"}),
    (422, {"detail": [{"loc": ["body", "item_ids"], "msg": "invalid selection"}]}),
    (503, {"success": False, "error": "Outcome unknown; refresh before retrying",
           "error_code": "batch_delete_recovery_pending", "operation_id": "fixture-operation"}),
])
def test_authoritative_errors_are_preserved_without_retry(proxy, status, body):
    proxy.state.status, proxy.state.body = status, body
    response = proxy.client.post(URL, json={"item_ids": []}, headers={
        "Authorization": "Bearer batch-owner-fixture",
    })
    assert response.status_code == status
    assert response.json() == body
    assert len(proxy.calls) == 1
    assert json.loads(proxy.calls[0].content) == {"item_ids": []}


@pytest.mark.parametrize("authorization,status", [(None, 401), ("Basic fixture", 401), ("Bearer invalid-fixture", 403)])
def test_unauthenticated_request_never_reaches_flowdoc(proxy, authorization, status):
    headers = {} if authorization is None else {"Authorization": authorization}
    response = proxy.client.post(URL, json={"item_ids": ["parent"]}, headers=headers)
    assert response.status_code == status
    assert response.json()["detail"]
    assert proxy.calls == []


def test_user_scope_is_request_auth_not_conversation_or_payload(proxy):
    for uid in ("batch-owner", "batch-other"):
        response = proxy.client.post(URL, params={"conversation_id": "same-conversation", "user_id": "batch-owner"},
            json={"item_ids": ["parent"]}, headers={"Authorization": f"Bearer {uid}-fixture"})
        assert response.status_code == 200
        assert proxy.calls[-1].headers["authorization"] == f"Bearer {uid}-fixture"
        assert not proxy.calls[-1].url.query
    assert len(proxy.calls) == 2


def test_cookie_auth_resolves_only_the_authenticated_user(proxy):
    proxy.client.cookies.set("estore_access_token", "batch-other-fixture")
    response = proxy.client.post(URL, json={"item_ids": ["parent"]})
    assert response.status_code == 200
    assert proxy.calls[0].headers["authorization"] == "Bearer batch-other-fixture"


def test_transport_failure_is_non_success_and_not_retried(proxy):
    proxy.state.failure = httpx.ReadTimeout("synthetic upstream timeout")
    response = proxy.client.post(URL, json={"item_ids": ["parent"]}, headers={
        "Authorization": "Bearer batch-owner-fixture",
    })
    assert response.status_code == 502
    assert response.json()["detail"]
    assert len(proxy.calls) == 1

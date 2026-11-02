"""GitHub OAuth navigation accepts SSO cookies and legacy token clients."""
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent.tools.github import api, oauth
from infra import redis_clients
from subsystems import user_system


@pytest.fixture
def client(monkeypatch):
    # All identities are synthetic; never consult a real user's session.
    monkeypatch.setattr(redis_clients, "redis_client_user", object())
    monkeypatch.setattr(user_system, "get_user_id_from_token",
                        lambda token, redis: "test-github-user" if token == "test-session" else None)
    monkeypatch.setattr(oauth, "is_configured", lambda: True)
    monkeypatch.setattr(oauth, "client_id", lambda: "test-client")
    monkeypatch.setattr(oauth, "store_state",
                        lambda uid: "test-state" if uid == "test-github-user" else None)
    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app, follow_redirects=False) as instance:
        yield instance


@pytest.mark.parametrize("mode", ["cookie", "query", "bearer"])
def test_oauth_start_authenticated_navigation(client, mode):
    kwargs = {}
    if mode == "cookie":
        client.cookies.set("estore_access_token", "test-session")
    elif mode == "query":
        kwargs["params"] = {"access_token": "test-session"}
    else:
        kwargs["headers"] = {"Authorization": "Bearer test-session"}
    response = client.get("/api/integrations/github/oauth/start", **kwargs)
    assert response.status_code == 302
    target = urlparse(response.headers["location"])
    assert target.netloc == "github.com"
    assert target.path == "/login/oauth/authorize"
    assert parse_qs(target.query)["state"] == ["test-state"]
    assert "test-session" not in response.headers["location"]


def test_oauth_start_requires_login(client):
    assert client.get("/api/integrations/github/oauth/start").status_code == 401


def test_oauth_start_rejects_invalid_cookie(client):
    client.cookies.set("estore_access_token", "invalid-session")
    assert client.get("/api/integrations/github/oauth/start").status_code == 403


def test_oauth_start_unconfigured(client, monkeypatch):
    monkeypatch.setattr(oauth, "is_configured", lambda: False)
    assert client.get("/api/integrations/github/oauth/start").status_code == 503

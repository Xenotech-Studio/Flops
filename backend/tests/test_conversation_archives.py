from concurrent.futures import ThreadPoolExecutor
from sqlite3 import OperationalError
from uuid import uuid4

import pytest
import redis
from fastapi.testclient import TestClient


@pytest.fixture
def archive_api(monkeypatch, pytestconfig):
    import server
    from infra import redis_clients

    with redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=1) as backing:
        assert backing.ping()
        monkeypatch.setattr(server, "redis_client_user", backing)
        monkeypatch.setattr(redis_clients, "redis_client_user", backing)
        monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
        yield server, backing


def test_conversation_archive_roundtrip_and_concurrent_updates(archive_api, monkeypatch):
    server, backing = archive_api

    def login():
        user_id, token = str(uuid4()), uuid4().hex
        backing.setex(f"access_token_lookup:{token}", 120, user_id)
        backing.setex(f"access_token:{user_id}:{token}", 120, "synthetic")
        return user_id, {"Authorization": f"Bearer {token}"}

    owner, owner_auth = login()
    _, other_auth = login()
    first, second = str(uuid4()), str(uuid4())
    for conv_id in (first, second):
        server.hybrid_store.save_conversation({
            "id": conv_id, "user_id": owner, "title": "Archived fixture",
            "meta": {"flowtask_project_id": "archive-project"},
        })

    route = "/api/user/conversation-archives"
    empty = {"conversation_ids": [], "epoch": "0", "seq": 0}

    def archive(conv_id, auth=owner_auth):
        return client.put(f"{route}/{conv_id}", headers=auth, json={"archived": True})

    client = TestClient(server.app)
    try:
        assert client.get(route).status_code == 401
        assert client.get(route, headers=owner_auth).json() == empty
        assert client.put(f"{route}/{first}", headers=owner_auth, json={"archived": "true"}).status_code == 422
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(archive, (first, second)))
        assert all(response.status_code == 200 for response in responses)
        state = client.get(route, headers=owner_auth).json()
        assert state["seq"] == 2 and state["epoch"] != "0"
        assert set(state["conversation_ids"]) == {first, second}
        assert all(response.json()["epoch"] == state["epoch"] for response in responses)
        assert archive(first).json() == state
        cards = client.post("/api/conversations/by_ids", headers=owner_auth, json={"ids": [first]}).json()
        assert cards[0]["flowtask_project_id"] == "archive-project"
        assert client.get(route, headers=other_auth).json() == empty
        assert archive(first, other_auth).status_code == 404
        assert client.put(f"{route}/{first}", headers=other_auth, json={"archived": False}).json() == empty
        restored = {"conversation_ids": [second], "epoch": state["epoch"], "seq": 3}
        assert client.put(f"{route}/{first}", headers=owner_auth, json={"archived": False}).json() == restored
        assert client.put(f"{route}/{first}", headers=owner_auth, json={"archived": False}).json() == restored
        # A failed canonical delete leaves membership and its revision intact.
        def unavailable(*args, **kwargs):
            raise OperationalError("synthetic SQLite failure")

        with monkeypatch.context() as fault:
            fault.setattr(server.hybrid_store, "delete_conversation", unavailable)
            with pytest.raises(OperationalError, match="synthetic SQLite failure"):
                client.delete(f"/api/conversations/{second}", headers=owner_auth)
        assert client.get(route, headers=owner_auth).json() == restored
        # No legacy Redis root is required to delete the canonical owned row.
        assert client.delete(f"/api/conversations/{second}", headers=owner_auth).status_code == 200
        assert client.get(route, headers=owner_auth).json() == {**restored, "conversation_ids": [], "seq": 4}
        assert archive(second).status_code == 404
    finally:
        client.close()

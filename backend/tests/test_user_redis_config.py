import asyncio
from urllib.parse import urlencode
from uuid import uuid4

import pytest
import redis
from fastapi import FastAPI

from subsystems.user_system import init_user_redis
from subsystems.user_system.redis_config import named_redis_from_url, redis_url_from_env


def test_account_startup_uses_named_identity_and_bytes(pytestconfig):
    socket = pytestconfig._flops_test_redis_socket
    user = "configured-account-" + uuid4().hex
    password = uuid4().hex
    key = f"user:{user}"
    with redis.Redis(unix_socket_path=socket, db=12) as admin:
        admin.acl_setuser(user, enabled=True, passwords=["+" + password],
                          keys=[key], commands=["+select", "+set", "+get"])
        url = "unix://" + socket + "?" + urlencode({
            "db": 12, "username": user, "password": password, "decode_responses": "true",
        })
        app = FastAPI()
        init_user_redis(app, redis_url=url)
        asyncio.run(app.router.startup())
        try:
            client = app.state.redis_user
            assert client.connection_pool.connection_kwargs["username"] == user
            assert client.set(key, b"synthetic")
            assert client.get(key) == b"synthetic"
            with pytest.raises(redis.exceptions.NoPermissionError):
                client.set("synthetic-unrelated-key", "denied")
        finally:
            asyncio.run(app.router.shutdown())


def test_named_config_rejects_default_and_does_not_echo_uri(pytestconfig):
    socket = pytestconfig._flops_test_redis_socket
    with pytest.raises(RuntimeError, match=r"^Configured Redis connection requires a named identity$"):
        named_redis_from_url("unix://" + socket + "?username=default&password=synthetic")
    with pytest.raises(RuntimeError, match=r"^Invalid named Redis connection configuration$"):
        named_redis_from_url("redis://test:synthetic@127.0.0.1:not-a-port/7")


def test_redis_url_can_be_loaded_from_a_credential_file(monkeypatch, tmp_path):
    name = "FLOPS_TEST_NAMED_REDIS_URI"
    credential = tmp_path / "credential"
    credential.write_text("synthetic-only\n")
    credential.chmod(0o600)
    monkeypatch.setenv(f"{name}_FILE", str(credential))
    assert redis_url_from_env(name) == "synthetic-only"
    monkeypatch.setenv(name, "ambiguous-source")
    with pytest.raises(RuntimeError, match="Set only one"):
        redis_url_from_env(name)

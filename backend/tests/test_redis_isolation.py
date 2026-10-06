"""正式 Redis 地址和固定用户键不得让测试写穿到正式库。"""
import json

import pytest
import redis


def test_legacy_client_uses_temporary_redis(pytestconfig):
    client = redis.Redis(host="localhost", port=6379, db=7, decode_responses=True)
    try:
        assert client.connection_pool.connection_kwargs["path"] == pytestconfig._flops_test_redis_socket
        assert client.config_get("port")["port"] == "0"
        assert client.config_get("appendonly")["appendonly"] == "no"
        assert client.config_get("save")["save"] == ""
        # 回归原事故：固定键覆盖发生在临时实例，且两个旧式客户端仍共享测试数据。
        key = "agent:test_isolation:default"
        client.set(key, json.dumps({"encrypted": True}))
        other = redis.StrictRedis("localhost", 6379, 7)
        try:
            assert json.loads(other.get(key)) == {"encrypted": True}
        finally:
            other.close()
            client.delete(key)
    finally:
        client.close()


def test_external_connection_pool_is_rejected():
    pool = redis.ConnectionPool(host="localhost", port=6379, db=7)
    try:
        with pytest.raises(RuntimeError, match="external Redis connection pool"):
            redis.Redis(connection_pool=pool)
    finally:
        pool.disconnect()


def test_external_redis_url_is_rejected():
    with pytest.raises(RuntimeError, match="external Redis connection pool"):
        redis.Redis.from_url("redis://localhost:6379/7")

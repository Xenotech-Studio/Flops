import json
from pathlib import Path
from uuid import uuid4

import redis

from backend.scripts.user_storage_preflight import inspect_user_storage
from infra import sqlite
from subsystems.auth_system.data import token, user


def test_preflight_counts_conflicts_without_repairing_stores(pytestconfig):
    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=13)
    before = inspect_user_storage(Path(sqlite.DB_PATH), r)
    prefix = "preflight-" + uuid4().hex
    shared, redis_only, sql_only = (prefix + suffix for suffix in ("-both", "-r", "-s"))
    user.save_user({"id": shared, "k_user_envelope": "sql-envelope"})
    user.save_user({"id": sql_only})
    token.save_token({"user_id": sql_only, "token": prefix + "-sql-token"})
    redis_record = json.dumps({"id": shared, "k_user_envelope": "redis-envelope"}).encode()
    r.set(f"user:{shared}", redis_record)
    r.set(f"user:{redis_only}", json.dumps({"id": redis_only, "email": "TEST@example.invalid"}))
    r.set("email_index:test@example.invalid", sql_only)
    r.set(f"user_deleted:{redis_only}", "{}")
    r.set(f"user_deleted:{sql_only}", "{}")
    r.sadd("users:index", shared, sql_only)
    r.set(f"access_token:{shared}:{prefix}-redis-token", "test device", ex=120)

    report = inspect_user_storage(Path(sqlite.DB_PATH), r)

    assert report["credential_conflicts"] == 1
    assert report["redis_only_users"] == 1
    assert report["sqlite_only_users"] == before["sqlite_only_users"] + 1
    assert report["live_with_deletion_archive"] == 1
    assert report["sqlite_only_with_deletion_archive"] == 1
    assert report["users_missing_from_list_index"] == 1
    assert report["list_index_users_without_profile"] == 1
    assert report["email_index_without_matching_profile"] == 1
    assert report["redis_only_tokens"] == 1
    assert report["sqlite_only_tokens"] == before["sqlite_only_tokens"] + 1
    assert prefix not in repr(report)
    assert r.get(f"user:{shared}") == redis_record
    assert user.get_user(shared)["k_user_envelope"] == "sql-envelope"
    assert not r.exists(f"access_token:{sql_only}:{prefix}-sql-token")

import sqlite3

import config
import pytest

from infra.account_startup import load_local_account_runtime


@pytest.fixture(autouse=True)
def clean_account_environment(monkeypatch):
    for name in ("FLOPS_ACCOUNT_PEERS", "FLOPS_SQLITE_ACCOUNTS", "FLOPS_USER_REDIS_URL",
                 "FLOPS_USER_REDIS_URL_FILE", "FLOPS_LEGACY_ACCOUNT_REDIS_URL",
                 "FLOPS_LEGACY_ACCOUNT_REDIS_URL_FILE", "FLOPS_ORDINARY_ACCOUNT_REDIS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delattr(config, "FLOPS_ACCOUNT_RUNTIME", raising=False)


def test_config_py_activates_sqlite_without_named_redis(monkeypatch):
    import json
    import os

    peers = {"flowdoc": {"secret": "synthetic" * 5}}
    monkeypatch.setattr(config, "FLOPS_ACCOUNT_RUNTIME", {"FLOPS_ACCOUNT_PEERS": peers}, raising=False)
    try:
        assert load_local_account_runtime("flops")
        assert os.environ["FLOPS_SQLITE_ACCOUNTS"] == "1"
        assert os.environ["FLOPS_ORDINARY_ACCOUNT_REDIS"] == "1"
        assert json.loads(os.environ["FLOPS_ACCOUNT_PEERS"]) == peers
        assert "FLOPS_USER_REDIS_URL" not in os.environ
    finally:
        for key in ("FLOPS_SQLITE_ACCOUNTS", "FLOPS_ORDINARY_ACCOUNT_REDIS", "FLOPS_ACCOUNT_PEERS"):
            os.environ.pop(key)


def test_missing_or_conflicting_config_does_not_fall_back(tmp_path, monkeypatch):
    database = tmp_path / "authority.sqlite"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE user_mutation_schema (version INTEGER)")
    monkeypatch.setenv("FLOPS_SQLITE_PATH", str(database))
    with pytest.raises(RuntimeError, match="Migrated accounts"):
        load_local_account_runtime("flops")
    monkeypatch.setattr(config, "FLOPS_ACCOUNT_RUNTIME", {"FLOPS_ACCOUNT_PEERS": {}}, raising=False)
    monkeypatch.setenv("FLOPS_USER_REDIS_URL", "redis://127.0.0.1:1/7")
    with pytest.raises(RuntimeError, match="conflicting"):
        load_local_account_runtime("flops")

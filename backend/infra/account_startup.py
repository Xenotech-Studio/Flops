"""Host-local account startup configuration."""


def load_local_account_runtime(service: str) -> bool:
    """Load optional account settings from the existing config.py."""
    import json
    import os
    from pathlib import Path
    import sqlite3
    from contextlib import closing
    from typing import cast

    try:
        import config
    except ModuleNotFoundError as exc:
        if exc.name != "config":
            raise
        received = None
    else:
        received = getattr(config, "FLOPS_ACCOUNT_RUNTIME", None)
    if received is None:
        configured = (
            (os.getenv("FLOPS_ACCOUNT_PEERS") or os.getenv("FLOPS_SQLITE_ACCOUNTS") == "1"
             or os.getenv("FLOPS_USER_REDIS_URL") or os.getenv("FLOPS_USER_REDIS_URL_FILE"))
            if service == "flops" else
            (os.getenv("FLOPS_ACCOUNT_PEER_URL") or os.getenv("FLOPS_LEGACY_ACCOUNT_REDIS_URL")
             or os.getenv("FLOPS_LEGACY_ACCOUNT_REDIS_URL_FILE"))
        )
        source = Path(os.getenv("FLOPS_SQLITE_PATH", "/home/ubuntu/database/flops.sqlite"))
        if not configured and source.is_file():
            with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as sql:
                if sql.execute("SELECT 1 FROM sqlite_schema WHERE name = 'user_mutation_schema'").fetchone():
                    raise RuntimeError("Migrated accounts require the local account runtime")
        return False
    try:
        if service == "flops":
            keys = {"FLOPS_ACCOUNT_PEERS"}
        else:
            keys = {
                "FLOPS_ACCOUNT_PEER_URL", "FLOPS_ACCOUNT_PEER_SECRET",
                "FLOPS_ACCOUNT_READER_REDIS_URL", "FLOPS_ACCOUNT_SESSION_REDIS_URL",
                service.upper() + "_BUSINESS_REDIS_URL",
            }
            if service == "gitdoc":
                keys.add("GITDOC_ACCOUNT_CLEANUP_SECRET")
        if not isinstance(received, dict):
            raise ValueError
        received = dict(cast(dict[str, object], received))
        if set(received) != keys:
            raise ValueError
        if service == "flops" and isinstance(received["FLOPS_ACCOUNT_PEERS"], dict):
            received["FLOPS_ACCOUNT_PEERS"] = json.dumps(received["FLOPS_ACCOUNT_PEERS"])
        settings: dict[str, str] = {}
        for key, value in received.items():
            if not isinstance(value, str) or not value:
                raise ValueError
            settings[key] = value
        if os.getenv("FLOPS_LEGACY_ACCOUNT_REDIS_URL") or os.getenv("FLOPS_LEGACY_ACCOUNT_REDIS_URL_FILE"):
            raise ValueError
        env = {**settings, "FLOPS_ORDINARY_ACCOUNT_REDIS": "1"}
        if service == "flops":
            env["FLOPS_SQLITE_ACCOUNTS"] = "1"
            if os.getenv("FLOPS_USER_REDIS_URL") or os.getenv("FLOPS_USER_REDIS_URL_FILE"):
                raise ValueError
        if any(key in os.environ and os.environ[key] != value for key, value in env.items()):
            raise ValueError
    except (KeyError, OSError, TypeError, UnicodeError, ValueError):
        raise RuntimeError("Invalid or conflicting local account runtime") from None
    os.environ.update(env)
    return True

"""Open an async Pub/Sub connection using the configured sync client's transport."""
from typing import Any, Dict

from redis.asyncio import Redis
from redis.connection import SSLConnection

from infra.redis_types import SyncRedisLike


def async_redis_for_pubsub(redis_client: SyncRedisLike) -> Redis:
    r: Any = redis_client
    pool = r.connection_pool
    opts = pool.connection_kwargs
    # Reuse this process's configured Redis connection (including isolated
    # test sockets). Never log connection kwargs or copy auth to framework.
    kwargs: Dict[str, Any] = {k: opts[k] for k in (
        "host", "port", "db", "username", "password", "socket_connect_timeout",
        "ssl_keyfile", "ssl_certfile", "ssl_cert_reqs", "ssl_ca_certs",
        "ssl_ca_data", "ssl_check_hostname",
    ) if k in opts}
    if opts.get("path"):
        kwargs["unix_socket_path"] = opts["path"]
    if issubclass(pool.connection_class, SSLConnection):
        kwargs["ssl"] = True
    return Redis(**kwargs)

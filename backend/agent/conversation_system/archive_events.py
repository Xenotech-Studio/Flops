"""Redis wakeups for durable conversation archive revisions."""

import asyncio
import logging
from hashlib import sha256
from typing import Any, Callable, cast

from redis.exceptions import RedisError

from infra.redis_pubsub import async_redis_for_pubsub
from infra.redis_types import SyncRedisLike

RECONCILE_SECONDS = 5.0
_logger = logging.getLogger(__name__)


def _channel(user_id: str) -> str:
    return "flops:conversation-archives:" + sha256(user_id.encode()).hexdigest()


def publish(redis: SyncRedisLike | None, user_id: str) -> None:
    if redis is None:
        return
    try:
        cast(Any, redis).publish(_channel(user_id), "1")
    except (RedisError, OSError):
        _logger.warning("Archive wakeup unavailable; streams will reconcile from SQLite")


async def listen(redis: SyncRedisLike | None, user_id: str, wake: Callable[[], None]) -> None:
    if redis is None:
        return
    while True:
        try:
            async with async_redis_for_pubsub(redis) as connection:
                async with cast(Any, connection).pubsub() as subscriber:
                    # An acknowledgement also catches writes between snapshot and subscription.
                    subscribe = asyncio.create_task(subscriber.subscribe(_channel(user_id)))
                    try:
                        await asyncio.shield(subscribe)
                    except asyncio.CancelledError:
                        subscribe.cancel()
                        await asyncio.gather(subscribe, return_exceptions=True)
                        raise
                    async for notice in subscriber.listen():
                        if notice.get("type") in ("subscribe", "message"):
                            wake()
        except (RedisError, OSError):
            await asyncio.sleep(RECONCILE_SECONDS)

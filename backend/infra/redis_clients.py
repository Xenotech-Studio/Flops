"""进程内的两个 Redis 客户端句柄，startup 时由 server.py 赋值、各处调用时读。

redis-py 5.x 的 ``Redis`` 方法签名同时服务同步/异步客户端（``Union[Awaitable[T], T]``），
纯同步用法下会在每个调用点带出 Awaitable 噪音；这两个句柄标成 ``common.redis_types.SyncRedisLike``
（只声明用到的同步方法子集），运行时行为不变。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from common.redis_types import SyncRedisLike

#: db=21：业务数据（云盘等）
redis_client: "Optional[SyncRedisLike]" = None

#: db=7：用户数据（用户、对话、token…）
redis_client_user: "Optional[SyncRedisLike]" = None

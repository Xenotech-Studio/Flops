"""同步 redis-py 客户端的最小类型协议。

redis-py 5.x 的 ``Redis``/``AsyncRedis`` 共用一套方法签名，标注成
``Union[Awaitable[T], T]``（同一份代码同时服务同步、异步客户端）。纯同步
用法下这个 Union 会在每个调用点带出 Awaitable 噪音，级联出一串
``reportUnknownMemberType``——这是库本身 stub 的限制，不是调用方代码的问题。

本协议只声明各模块实际用到的同步方法子集，按需扩展，不追求覆盖 redis-py
全部 API；跨模块共用同一份，不用各处各写一份局部 Protocol。
"""
from __future__ import annotations

from typing import Any, Iterator, Optional, Protocol, Sequence, Set, Union, runtime_checkable


@runtime_checkable
class SyncRedisLike(Protocol):
    """同步 redis-py 客户端用到的方法子集。"""

    def get(self, name: Union[bytes, str]) -> Any: ...

    def set(
        self,
        name: Union[bytes, str],
        value: Any,
        *,
        ex: Any = None,
        px: Any = None,
        nx: bool = False,
        xx: bool = False,
        **kwargs: Any,
    ) -> Any: ...

    def setex(self, name: Union[bytes, str], time: Any, value: Any) -> Any: ...

    def delete(self, *names: Union[bytes, str]) -> int: ...

    def exists(self, *names: Union[bytes, str]) -> int: ...

    def incr(self, name: Union[bytes, str], amount: int = 1) -> int: ...

    def expire(self, name: Union[bytes, str], time: Any) -> bool: ...

    def ttl(self, name: Union[bytes, str]) -> int: ...

    def keys(self, pattern: Union[bytes, str] = "*") -> Any: ...

    def hget(self, name: Union[bytes, str], key: Union[bytes, str]) -> Any: ...

    def hmget(self, name: Union[bytes, str], keys: Sequence[str]) -> Union[list[Any], tuple[Any, ...], None]: ...

    def hset(
        self,
        name: Union[bytes, str],
        key: Optional[Union[bytes, str]] = None,
        value: Any = None,
        mapping: Optional[Any] = None,
        items: Optional[Any] = None,
    ) -> int: ...

    def hgetall(self, name: Union[bytes, str]) -> Any: ...

    def hdel(self, name: Union[bytes, str], *keys: Union[bytes, str]) -> int: ...

    def sadd(self, name: str, *values: Any) -> int: ...

    def srem(self, name: str, *values: Any) -> int: ...

    def scard(self, name: str) -> int: ...

    def smembers(self, name: str) -> Set[Any]: ...

    def scan_iter(
        self, match: Optional[str] = None, count: Optional[int] = None
    ) -> Iterator[Any]: ...

    def zadd(self, name: str, mapping: Any, **kwargs: Any) -> Any: ...

    def zrem(self, name: str, *values: Any) -> Any: ...

    def zremrangebyscore(self, name: str, min: Any, max: Any) -> Any: ...

    def zrange(self, name: str, start: int, end: int, **kwargs: Any) -> Any: ...

    def zrangebyscore(self, name: str, min: Any, max: Any, **kwargs: Any) -> Any: ...

    def zrevrange(self, name: str, start: int, end: int, **kwargs: Any) -> Any: ...

    def pipeline(self, transaction: bool = True) -> "SyncPipelineLike": ...

    def sismember(self, name: str, value: Any) -> bool: ...

    def llen(self, name: Union[bytes, str]) -> int: ...

    def lrem(self, name: str, count: int, value: Any) -> int: ...

    def lrange(self, name: str, start: int, end: int) -> Any: ...

    def mget(self, keys: Any, *args: Any) -> Any: ...

    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any: ...

    def ping(self, **kwargs: Any) -> Any: ...

    def scan(
        self,
        cursor: int = 0,
        match: Optional[Union[bytes, str]] = None,
        count: Optional[int] = None,
        _type: Optional[str] = None,
        **kwargs: Any,
    ) -> Any: ...


@runtime_checkable
class SyncPipelineLike(SyncRedisLike, Protocol):
    """``SyncRedisLike.pipeline()`` 返回的对象：普通命令子集 + 事务控制。

    可作 context manager（``with r.pipeline() as pipe:``）用，也可以直接
    ``pipe = r.pipeline()`` 手动 ``execute()``。
    """

    def watch(self, *names: Union[bytes, str]) -> None: ...

    def unwatch(self) -> Any: ...

    def multi(self) -> None: ...

    def execute(self, raise_on_error: bool = True) -> Any: ...

    def reset(self) -> None: ...

    def __enter__(self) -> "SyncPipelineLike": ...

    def __exit__(self, *exc_info: Any) -> None: ...


__all__ = ["SyncRedisLike", "SyncPipelineLike"]

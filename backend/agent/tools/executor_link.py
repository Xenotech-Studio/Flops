"""执行端投递中枢的产品接线：内核 ``ExecutorLink`` + Redis 版 ``DispatchLedger``。

机制在内核（``flops_agent.executor.link``：派发、等结果、去重、暂存、ack）；这里只有
部署事实 —— 两张跨进程小表放在哪、活多久：

- ``executor_result_dedup:{task_id}``  str，TTL 1h：已收过终态的 task_id（执行端 outbox 重发去重）
- ``executor_result_park:{task_id}``   str JSON，TTL 1h：无人等待时的终态暂存（续起的 run 来取）

server.py 的 ``ws_executor`` 把执行端每条消息交给 ``link.receive``，
``_send_run_tool_and_wait_stream`` 经 ``link.dispatch`` 派发。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from flops_agent.executor import ExecutorLink

from infra import redis_clients

_TTL_SECONDS = 3600


def _dedup_key(task_id: str) -> str:
    return f"executor_result_dedup:{task_id}"


def _park_key(task_id: str) -> str:
    return f"executor_result_park:{task_id}"


class RedisDispatchLedger:
    """``DispatchLedger`` 的 Redis 实现。客户端在调用时取（startup 之后才注入）；
    没有客户端时按「没见过 / 没暂存」处理 —— 副轨失败不炸投递。"""

    @staticmethod
    def _client() -> Any:
        return redis_clients.redis_client_user

    def seen(self, task_id: str) -> bool:
        r = self._client()
        if r is None or not task_id:
            return False
        return bool(r.exists(_dedup_key(task_id)))

    def mark_seen(self, task_id: str) -> None:
        r = self._client()
        if r is None or not task_id:
            return
        r.set(_dedup_key(task_id), "1", ex=_TTL_SECONDS)

    def park(self, task_id: str, outcome: Dict[str, Any]) -> None:
        r = self._client()
        if r is None or not task_id:
            return
        r.set(_park_key(task_id), json.dumps(outcome, ensure_ascii=False), ex=_TTL_SECONDS)

    def take_parked(self, task_id: str) -> Optional[Dict[str, Any]]:
        r = self._client()
        if r is None or not task_id:
            return None
        key = _park_key(task_id)
        raw: Any = r.get(key)
        if raw is None:
            return None
        r.delete(key)
        loaded: Any = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
        return loaded if isinstance(loaded, dict) else None  # pyright: ignore[reportUnknownVariableType] —— Redis 载荷是外部边界


#: 进程唯一的投递中枢（传输层与执行器路由共用）。
link = ExecutorLink(ledger=RedisDispatchLedger())

__all__ = ["link", "RedisDispatchLedger"]

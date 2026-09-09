"""ExecutorLink —— server 侧的投递中枢：派发、等结果、去重、暂存、确认。

一次远端工具调用在 server 进程里的生命周期：

    dispatch(task_id, send, message)          ← Runner 经执行器路由进来
        ├─ 登记等待队列 _waiting[task_id]
        ├─ send(run_tool)                     （续派时不发：执行端手里还有这个 task）
        └─ 逐条消费队列：chunk/meta → stream_sink；result/failed → 返回
    receive(message)                          ← 传输层收到执行端任何一条消息就交来
        ├─ stream_chunk / stream_meta → 推给等待者（没人等就丢：增量不值得存）
        └─ result / failed → 按 task_id 去重 → 有人等就推，没人等就 **暂存**（park）
                                             → 无论如何返回 ack 让传输层回给执行端

为什么要去重与暂存：执行端在 ack 之前会一直重发终态（见 protocol 的 outbox 语义）。
server 重启后，(a) 同一终态可能到两次 —— 去重；(b) 终态到达时续起的 run 还没重新
登记队列（或已经不在了）—— 暂存，等 :meth:`dispatch` 以 ``resume=True`` 进来时先取。
这两张表要跨进程存活，所以是 :class:`DispatchLedger` 协议（产品层用 Redis 实现，
TTL 是部署事实）；进程内的等待队列不需要跨进程 —— 重启后队列就该是空的。

增量喂给 ``stream_sink`` 的形态是框架工具增量词汇：``{"stdout_append": str}``（另带
执行端附的 ``patches``）与 ``{"set": {...}}``；产品层要别的形态传 ``translate``。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, Optional, Protocol, runtime_checkable

from . import protocol as P

logger = logging.getLogger(__name__)

SendFn = Callable[[Dict[str, Any]], Awaitable[Any]]
StreamSink = Callable[[Dict[str, Any]], None]
Translate = Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]


@runtime_checkable
class DispatchLedger(Protocol):
    """跨进程存活的两张小表：已收终态的 task_id（去重）、无人等待时的终态暂存（park）。

    实现内部失败应自行兜底（记日志、按「没见过 / 没暂存」处理）—— 这是副轨，
    绝不该炸断投递。
    """

    def seen(self, task_id: str) -> bool:
        """这个 task 的终态是否已经收过。"""
        ...

    def mark_seen(self, task_id: str) -> None:
        ...

    def park(self, task_id: str, outcome: Dict[str, Any]) -> None:
        """无人等待时暂存终态（``protocol.outcome_of`` 的形态）。"""
        ...

    def take_parked(self, task_id: str) -> Optional[Dict[str, Any]]:
        """取走暂存的终态（取即删），没有返回 None。"""
        ...


class InMemoryDispatchLedger:
    """进程内参考实现（测试 / 单机）。**不跨进程**，重启即空 —— 真实部署换持久存储。"""

    def __init__(self) -> None:
        self._seen: set[str] = set()
        self._parked: Dict[str, Dict[str, Any]] = {}

    def seen(self, task_id: str) -> bool:
        return task_id in self._seen

    def mark_seen(self, task_id: str) -> None:
        self._seen.add(task_id)

    def park(self, task_id: str, outcome: Dict[str, Any]) -> None:
        self._parked[task_id] = dict(outcome)

    def take_parked(self, task_id: str) -> Optional[Dict[str, Any]]:
        return self._parked.pop(task_id, None)


def default_translate(message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """执行端增量消息 → 喂给 ``stream_sink`` 的工具增量；不值得转发的返回 None。"""
    mtype = message.get("type")
    if mtype == P.STREAM_META:
        fields = message.get("set")
        if isinstance(fields, dict) and fields:
            return {"set": fields}
        return None
    if mtype == P.STREAM_CHUNK:
        delta: Dict[str, Any] = {}
        chunk = message.get("chunk")
        if chunk is not None and str(chunk):
            delta["stdout_append"] = str(chunk)
        if message.get("patches") is not None:
            delta["patches"] = message["patches"]
        return delta or None
    return None


class ExecutorLink:
    """投递中枢。一个 server 进程一个实例；传输层（WS handler 等）与执行器路由共用。"""

    def __init__(self, *, ledger: Optional[DispatchLedger] = None) -> None:
        self.ledger: DispatchLedger = ledger if ledger is not None else InMemoryDispatchLedger()
        self._waiting: Dict[str, "asyncio.Queue[Dict[str, Any]]"] = {}

    # ── 传输层入口 ─────────────────────────────────────────────────────────

    def handles(self, message_type: Any) -> bool:
        """这条消息是不是投递协议的回传（其余类型由产品层自己处理）。"""
        return message_type in P.INBOUND_TYPES

    def receive(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """收下执行端的一条回传。返回要回给执行端的 ack（None = 不用回）。

        非投递协议的消息、缺 ``task_id`` 的消息一律忽略并返回 None，传输层可以把
        收到的每条消息都先交来再判断自己的类型。
        """
        mtype = message.get("type")
        if not self.handles(mtype):
            return None
        task_id = P.task_id_of(message)
        if not task_id:
            return None
        if mtype in P.TERMINAL_TYPES:
            if not self._seen(task_id):
                self._mark_seen(task_id)
                queue = self._waiting.get(task_id)
                if queue is not None:
                    queue.put_nowait(message)
                else:
                    # 没人等：worker 已退 / 续起的 run 还没重新登记 —— 暂存，续派时来取。
                    self._park(task_id, P.outcome_of(message))
            # 重复终态也要 ack：执行端要的只是「server 不会再向我要这条」。
            return P.result_ack(task_id)
        queue = self._waiting.get(task_id)
        if queue is not None:
            queue.put_nowait(message)
        return None

    def waiting(self, task_id: str) -> bool:
        """进程内是否有人在等这个 task。"""
        return task_id in self._waiting

    # ── 派发入口 ───────────────────────────────────────────────────────────

    async def dispatch(
        self,
        *,
        task_id: str,
        message: Dict[str, Any],
        send: Optional[SendFn],
        stream_sink: Optional[StreamSink] = None,
        timeout: float,
        resume: bool = False,
        translate: Optional[Translate] = None,
    ) -> Any:
        """派发一次并等到终态。返回交回模型的工具结果（``protocol.outcome_to_tool_result``）。

        ``resume=True`` = 续派：这个 ``task_id`` 上一进程已经发出去过，执行端手里有它 ——
        先取暂存的终态，没有就登记队列等执行端重连后回放，**不再发 run_tool**（重发
        就是重复执行）。``send`` 只在非续派时用；续派可为 None。
        超时返回 ``{"success": False, "error": "Timeout (…s)"}``。
        """
        if resume:
            parked = self._take_parked(task_id)
            if parked is not None:
                logger.info("dispatch resume: drained parked %s for task=%s", parked.get("type"), task_id)
                return P.outcome_to_tool_result(parked)
        elif send is None:
            raise ValueError("dispatch without a transport: send is required unless resume=True")
        queue: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()
        self._waiting[task_id] = queue
        to_delta = translate or default_translate
        try:
            if not resume:
                await send(message)  # pyright: ignore[reportOptionalCall] —— 上方已排除 None
            else:
                logger.info("dispatch resume: waiting for replay of task=%s (run_tool not re-sent)", task_id)
            loop = asyncio.get_event_loop()
            deadline = loop.time() + timeout
            while True:
                remaining = max(0.01, deadline - loop.time())
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    return {"success": False, "error": f"Timeout ({timeout}s)"}
                mtype = msg.get("type")
                if mtype in P.TERMINAL_TYPES:
                    return P.outcome_to_tool_result(P.outcome_of(msg))
                if stream_sink is not None:
                    delta = to_delta(msg)
                    if delta:
                        stream_sink(delta)
        finally:
            self._waiting.pop(task_id, None)

    # ── ledger 兜底包装：副轨失败不炸投递 ───────────────────────────────────

    def _seen(self, task_id: str) -> bool:
        try:
            return bool(self.ledger.seen(task_id))
        except Exception:
            logger.warning("dispatch ledger seen() failed task=%s (treated as unseen)", task_id, exc_info=True)
            return False

    def _mark_seen(self, task_id: str) -> None:
        try:
            self.ledger.mark_seen(task_id)
        except Exception:
            logger.warning("dispatch ledger mark_seen() failed task=%s", task_id, exc_info=True)

    def _park(self, task_id: str, outcome: Dict[str, Any]) -> None:
        try:
            self.ledger.park(task_id, outcome)
        except Exception:
            logger.warning("dispatch ledger park() failed task=%s (outcome lost)", task_id, exc_info=True)

    def _take_parked(self, task_id: str) -> Optional[Dict[str, Any]]:
        try:
            return self.ledger.take_parked(task_id)
        except Exception:
            logger.warning("dispatch ledger take_parked() failed task=%s", task_id, exc_info=True)
            return None


__all__ = ["DispatchLedger", "InMemoryDispatchLedger", "ExecutorLink", "default_translate"]

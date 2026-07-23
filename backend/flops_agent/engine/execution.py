"""Run —— 一轮执行。

**它不是「一个待消费的流」，是「一个正在进行的过程」。** 这个区别决定了整个形状：

* 执行在后台自行推进，**不因没人订阅而停下** —— 客户端关掉标签页，后台任务与长
  工具调用照跑不误。
* 订阅者来去自由，**可以有多个**（多设备、刷新、重连），各自从任意位置接入。
* 因此「迭代 run」不是「驱动 run」，而是「订阅 run」。

结构上是两套视图，用游标缝合：

===========  ==============================  ===================  =========================
视图          内容                             给谁                  为什么
===========  ==============================  ===================  =========================
live tap     原始逐个事件                       当前在线的订阅者        打字机效果要细
log          合并后的段（由 Coalescer 决定）      重连 / 新接入者补历史    重放五千个单 token
                                                                  事件，网络与渲染都是浪费
===========  ==============================  ===================  =========================

合并发生在**写入时**：每个事件同时进合并器（攒成段落进 log）和发给在线订阅者。
合并器是**有状态的** —— 它维护一个「正在攒」的 pending，只在攒不下去时吐出成段，
所以运行结束必须 ``flush()``，否则 log 缺尾巴。

.. warning::
   **游标必须由服务端给出，客户端不能自己数。** log 的下标空间由合并器决定，
   与原始事件数不是一一对应 —— 订阅者收的是原始事件、log 存的是合并段，
   它无法通过「我收到几个」推算自己在 log 里的位置。断线重连必须回传
   :attr:`Delivery.cursor`。这一条不写进契约使用者一定会踩，所以游标被放进了
   **每一次投递的返回值**里，让人想忘也忘不掉。

（模块名为 ``execution`` 而非 ``run``：``flops_agent.run`` 现被一个遗留的
ChatV2 专用包占着 —— 那是产品代码住在内核里，待搬回产品侧后此模块可改名。
对外只暴露类名，模块路径使用者不会打到。）
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, AsyncIterator, Dict, List, Optional, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


class RunStatus(str, Enum):
    """一轮执行的状态。"""

    RUNNING = "running"
    DONE = "done"
    """正常跑完。"""
    STOPPED = "stopped"
    """被 :meth:`Run.stop` 打断。"""
    FAILED = "failed"
    """执行中抛了异常。"""
    SUSPENDED = "suspended"
    """停在等待用户回应处（确认卡 / 选择题），等另一次请求把它续起。"""


@dataclass(frozen=True)
class Delivery:
    """一次投递：事件 + 收到它时的游标。

    ``cursor`` 是**断线重连的凭据** —— 下次 ``subscribe(from_cursor=cursor)``
    即可不重不漏地接上。它不等于「第几个事件」，见模块文档的警告。
    """

    event: Any
    cursor: int
    replayed: bool = False
    """True = 补历史（来自 log，已合并）；False = 实时（原始粒度）。"""


@runtime_checkable
class Coalescer(Protocol):
    """实时事件 → 日志段。**机制在内核，策略由宿主定。**

    哪些事件能合、怎么合，是与前端渲染逻辑对死的契约，属于产品知识；
    内核只负责「边写边合、结束时收尾」这套机制。默认实现是恒等
    （log 与实时同粒度，游标就等于事件序号），第三方无需了解此概念。
    """

    def feed(self, event: Any) -> List[Any]:
        """吃一个事件，吐出**已经攒完**的段（可能为空 —— 还在攒）。"""
        ...

    def flush(self) -> List[Any]:
        """运行结束：把正攒着的那段吐出来。不调则 log 缺尾巴。"""
        ...


class PassthroughCoalescer:
    """默认合并器：不合并。log 与实时同粒度，游标即事件序号。"""

    def feed(self, event: Any) -> List[Any]:
        return [event]

    def flush(self) -> List[Any]:
        return []


class Run:
    """一轮执行的把手。

    调用方拿到它之后可以：迭代（=订阅）、按游标重新订阅、打断、查状态。
    **驱动它前进的是 Runner，不是迭代它的人。**
    """

    def __init__(
        self,
        run_id: str,
        *,
        session_id: str = "",
        owner_id: str = "",
        coalescer: Optional[Coalescer] = None,
        store: Any = None,
    ):
        self.id = run_id
        self.session_id = session_id
        self.owner_id = owner_id
        self._coalescer: Coalescer = coalescer or PassthroughCoalescer()
        self._log: List[Any] = []
        self._subscribers: set = set()
        self._status = RunStatus.RUNNING
        self._error: Optional[BaseException] = None
        self._stop_requested = False
        self._stop_listeners: List[Any] = []
        self._lock = asyncio.Lock()
        self._finished = asyncio.Event()
        self.created_at = time.time()
        self.finished_at: Optional[float] = None
        #: 被关停/重载打断（非用户取消）。``Runtime.shutdown`` 置位；``finish`` 据此
        #: 在 store 落 interrupted 而非 done，宿主的恢复流程据此找回续跑。
        self.interrupted = False
        # RunStore（可选）：日志段与终态跨进程存活。构造即登记；store 实现自行兜底
        # 异常 —— 持久化是尽力而为的副轨，绝不炸断 run（这里再兜一层是防实现漏兜）。
        self._store = store
        if store is not None:
            try:
                store.create_run(run_id, owner_id, session_id)
            except Exception:
                logger.exception("run store create_run failed run=%s", run_id)

    # ── 状态 ─────────────────────────────────────────────────────────────────

    @property
    def status(self) -> RunStatus:
        return self._status

    @property
    def done(self) -> bool:
        return self._status is not RunStatus.RUNNING

    @property
    def error(self) -> Optional[BaseException]:
        """``FAILED`` 时的异常。"""
        return self._error

    @property
    def cursor(self) -> int:
        """当前 log 长度 —— 从这里订阅就是「只要新的」。"""
        return len(self._log)

    @property
    def stop_requested(self) -> bool:
        """是否已请求打断。执行方在检查点读它来决定收尾。"""
        return self._stop_requested

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    # ── 写入侧（Runner 调用）────────────────────────────────────────────────

    async def emit(self, event: Any) -> None:
        """产出一个事件：进合并器攒 log（接了 store 则同步落盘），原样发给在线订阅者。"""
        parts = self._coalescer.feed(event)
        async with self._lock:
            self._log.extend(parts)
            cursor = len(self._log)
            targets = list(self._subscribers)
        self._persist_parts(parts)
        delivery = Delivery(event=event, cursor=cursor, replayed=False)
        for q in targets:
            try:
                q.put_nowait(delivery)
            except Exception:
                # 订阅者队列满 / 已弃：丢这一份即可，它重连时能从 log 补回
                pass

    def _persist_parts(self, parts: List[Any]) -> None:
        if not parts or self._store is None:
            return
        try:
            self._store.append_chunks(self.id, parts)
        except Exception:
            logger.exception("run store append_chunks failed run=%s", self.id)

    async def finish(
        self,
        status: RunStatus = RunStatus.DONE,
        *,
        error: Optional[BaseException] = None,
    ) -> None:
        """收尾：冲出合并器残留、置终态、唤醒所有订阅者。幂等。

        失败时**先发一个 Error 事件再发哨兵**。不发的话订阅者只看到流正常结束 ——
        它无从区分「跑完了」和「炸了」，用户看到的是一段没有下文的回复，没有任何
        错误提示。终态记在 Run 上不够：断线重连的订阅者拿到的是 log，log 里没有
        这条它就永远看不到。
        """
        if status is RunStatus.FAILED and error is not None and not self.done:
            from flops_agent.entities.events import Error as _ErrorEvent

            await self.emit(_ErrorEvent(message=str(error) or type(error).__name__, exc=error))
        flush_parts = self._coalescer.flush()
        async with self._lock:
            if self.done:
                return
            self._log.extend(flush_parts)
            buf_len = len(self._log)
            self._status = status
            self._error = error
            targets = list(self._subscribers)
            self._subscribers.clear()
        self.finished_at = time.time()
        self._persist_parts(flush_parts)
        if self._store is not None:
            try:
                if self.interrupted:
                    self._store.mark_interrupted(self.id)
                else:
                    # 终态如实落 store（done/stopped/failed/suspended）——曾硬编码
                    # "done"，挂起 run 在 store 里被记成正常跑完，按会话判活/查询
                    # 全被误导。
                    self._store.mark_finished(self.id, status=str(status.value))
            except Exception:
                logger.exception("run store mark_finished/interrupted failed run=%s", self.id)
        # 哨兵前投递 seam：宿主可给在线订阅者补终帧（如"最终重连游标"——flush 残段
        # 订阅者已实时看过，只差新游标；这类帧**不进 log**，进了会让重连者收到陈旧游标）。
        for extra in self._pre_sentinel_deliveries(flush_parts, buf_len):
            for q in targets:
                try:
                    q.put_nowait(extra)
                except Exception:
                    pass
        for q in targets:
            try:
                q.put_nowait(None)     # 哨兵：订阅者据此结束迭代
            except Exception:
                pass
        self._finished.set()

    def _pre_sentinel_deliveries(self, flush_parts: List[Any], buf_len: int) -> List["Delivery"]:
        """finish 收尾、哨兵之前要补投给在线订阅者的 Delivery（不进 log）。默认无。"""
        return []

    async def interrupt_for_shutdown(self) -> None:
        """关停打断：置 interrupted、store 落标、唤醒全部订阅者 —— **不置终态**。

        与 :meth:`finish` 的分别：关停时驱动任务尚在（随后被宿主/事件循环取消），
        run 不该被标成 done —— 恢复流程要靠 store 里的 interrupted 找回它续跑。
        订阅者收哨兵立即关流（前端据此走重连），与历史产品清扫钩子语义一致。
        """
        async with self._lock:
            if self.done:
                return
            self.interrupted = True
            targets = list(self._subscribers)
        if self._store is not None:
            try:
                self._store.mark_interrupted(self.id)
            except Exception:
                logger.exception("run store mark_interrupted failed run=%s", self.id)
        for q in targets:
            try:
                q.put_nowait(None)
            except Exception:
                pass

    # ── 读取侧（订阅者）─────────────────────────────────────────────────────

    async def subscribe(self, from_cursor: int = 0) -> AsyncIterator[Delivery]:
        """订阅：先补 ``log[from_cursor:]``，再追实时。

        Args:
            from_cursor: 起始游标。``0`` = 从头补全部历史（新客户端的常态）；
                重连时传上次收到的 :attr:`Delivery.cursor`。

        补历史与追实时的**粒度不同**（前者是合并段、后者是原始事件），这是有意的：
        历史要省、实时要细。使用者不该假设两段能一一对应或据此去重。
        """
        idx = max(0, int(from_cursor or 0))
        async with self._lock:
            backlog = list(self._log[idx:])
            q: Optional[asyncio.Queue] = None
            if not self.done:
                q = asyncio.Queue()
                self._subscribers.add(q)
        # 补历史在锁外投递：log 很大时 yield 期间不该占着锁挡住 emit
        for i, part in enumerate(backlog, start=idx + 1):
            yield Delivery(event=part, cursor=i, replayed=True)
        if q is None:
            return
        try:
            while True:
                item = await q.get()
                if item is None:
                    return
                yield item
        finally:
            async with self._lock:
                self._subscribers.discard(q)

    def __aiter__(self) -> AsyncIterator[Delivery]:
        """默认订阅：从头补历史 + 追实时。

        主路径（刚起 run 的那个客户端）此时 log 还是空的，等价于全程实时，无代价。
        """
        return self.subscribe(0)

    async def wait(self) -> RunStatus:
        """等这一轮结束，返回终态。"""
        await self._finished.wait()
        return self._status

    # ── 打断 ─────────────────────────────────────────────────────────────────

    def on_stop(self, fn: Any) -> None:
        """注册打断监听器（同步或 async 可调用）。首次 ``stop()`` 生效时逐个调用。

        用途：把「这一轮停了」传播给**在途的**外部执行 —— 检查点轮询只能在边界
        停下，正在跑的长工具（如宿主执行端上的子进程）需要有人当场去喊停。
        监听器异常只记日志，不影响打断本身。已停后再注册立即触发。"""
        if self._stop_requested:
            self._fire_stop_listener(fn)
            return
        self._stop_listeners.append(fn)

    def _fire_stop_listener(self, fn: Any) -> None:
        try:
            result = fn()
            if asyncio.iscoroutine(result):
                asyncio.ensure_future(result)
        except Exception:
            logger.exception("run stop listener failed run=%s", self.id)

    async def stop(self) -> None:
        """请求打断。

        **只置标志，不强杀** —— 执行方会在下一个检查点看到并正常收尾（落库、
        发终止事件）。强杀会留下半截状态，那正是要避免的。幂等；首次生效时
        触发 ``on_stop`` 监听器（传播到在途外部执行）。"""
        if self._stop_requested:
            return
        self._stop_requested = True
        for fn in self._stop_listeners:
            self._fire_stop_listener(fn)

    def __repr__(self) -> str:
        return (f"<Run {self.id} session={self.session_id} {self._status.value} "
                f"log={len(self._log)} subs={len(self._subscribers)}>")


class RunPool:
    """在途 Run 登记表。

    只装「正在跑」的 —— 为的是能按会话找到它去打断、或让第二个客户端接上同一条流。
    跑完即 :meth:`discard`；对话态的唯一真相始终在 database，不在这里。

    按 ``session_id`` 索引：同一场对话同时只允许一轮在跑。
    """

    def __init__(self) -> None:
        self._by_session: Dict[str, Run] = {}
        self._by_id: Dict[str, Run] = {}

    def add(self, run: Run) -> None:
        if run.session_id:
            self._by_session[run.session_id] = run
        self._by_id[run.id] = run

    def find(self, session_id: str) -> Optional[Run]:
        """找这场对话正在跑的那一轮。"""
        return self._by_session.get(session_id)

    def get(self, run_id: str) -> Optional[Run]:
        """按 run id 精确取（重连时客户端会带上它）。"""
        return self._by_id.get(run_id)

    def discard(self, run: Run) -> None:
        self._by_id.pop(run.id, None)
        if self._by_session.get(run.session_id) is run:
            self._by_session.pop(run.session_id, None)

    def active_sessions(self) -> List[str]:
        return list(self._by_session)

    def active(self) -> List["Run"]:
        """全部在途 Run 的快照（关停清扫 / 监护巡检用）。"""
        return list(self._by_id.values())

    def __len__(self) -> int:
        return len(self._by_id)


__all__ = [
    "Run",
    "RunPool",
    "RunStatus",
    "Delivery",
    "Coalescer",
    "PassthroughCoalescer",
]

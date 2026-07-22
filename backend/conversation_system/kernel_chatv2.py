"""内核 Run 承载 chat_v2（Run 统一第 6 步）。

自本步起，chat_v2 的**执行与投递**由内核 ``flops_agent.execution.Run`` 拥有：
``runtime.start()`` 起后台任务驱动、``run.subscribe(from_cursor)`` 只读订阅。
本模块是产品在内核 Run 上补的两块产品知识：

- :class:`PersistingChatV2Coalescer` —— 合并（ChatV2StreamCoalescer）仍是唯一一次，
  但每段合并产物顺手落进 ``ChatV2RunStore``（Redis），让 buffer 跨进程存活
  （reload 后 subscribe_only 重连 / recovery 续跑）。**单点合并是游标一致性的前提**：
  内核 log 与 Redis buffer 出自同一个实例，下标必然一致（RUN_UNIFICATION 第 2 条）。
- :class:`KernelChatV2Run` —— 内核 Run 的产品子类，补齐 chat_v2 外围一直在用的
  面：``is_active`` / ``worker_task`` / ``interrupted`` / ``finished_at`` /
  ``from_redis`` 只读重建 / finish 时的 store 标记与 ``v2_buffer_cursor`` 尾帧。

事件形态：本阶段 run 里流动的"事件"是**序列化后的 SSE chunk 字符串**（与
ChatV2RunStore 的持久化形态一致）。第 8 步钩子体搬进 FlopsRunner 后，事件才逐步
类型化。

过渡期声明：``finish()`` 覆写与 ``from_redis`` 直接触内核 Run 的私有字段
（``_log`` / ``_status`` / ``_subscribers`` / ``_finished``）。这是迁移窗口内的
特权访问 —— 内核与本文件同仓同改；等 ChatV2RunStore 的职责收进内核 Database
形态（第 9 步之后）一并消除。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, List, Optional, Tuple

from flops_agent.execution import Delivery, Run, RunStatus
from llm_system.stream_coalescer_impl import ChatV2StreamCoalescer

from .chatv2_run import get_run_store

logger = logging.getLogger(__name__)


class PersistingChatV2Coalescer(ChatV2StreamCoalescer):
    """合并 + 落盘：每段合并产物同步写进 ``ChatV2RunStore``。

    构造时建 run 记录（与历史 ``ChatV2Run.__init__`` 的 ``create_run`` 同时机 ——
    coalescer 工厂在 ``runtime.start`` 内、后台任务起跑**之前**同步执行，保证首段
    chunk 落盘时 meta 已存在）。store 未注入（纯进程内模式）时全部降级 no-op。
    """

    def __init__(self, run_id: str, user_id: str, conversation_id: str) -> None:
        super().__init__()
        self.run_id = run_id
        store = get_run_store()
        if store is not None:
            try:
                store.create_run(run_id, user_id, conversation_id)
            except Exception:
                logger.exception("chatv2 store create_run failed run_id=%s", run_id)

    def _persist(self, parts: List[str]) -> None:
        if not parts:
            return
        store = get_run_store()
        if store is None:
            return
        try:
            store.append_chunks(self.run_id, parts)
        except Exception:
            logger.exception("chatv2 store append_chunks failed run_id=%s", self.run_id)

    def feed(self, chunk: str) -> List[str]:
        parts = super().feed(chunk)
        self._persist(parts)
        return parts

    def flush(self) -> List[str]:
        parts = super().flush()
        self._persist(parts)
        return parts


class KernelChatV2Run(Run):
    """chat_v2 的运行把手 = 内核 Run + 产品外围所需的面。

    ``user_id`` / ``conversation_id`` 由 ``chat_stream`` 在 ``runtime.start`` 返回后、
    首个 await 之前补上（内核构造签名不含产品字段；同步窗口内无并发观察者）。
    """

    user_id: str = ""
    conversation_id: str = ""

    def __init__(self, run_id: str, *, session_id: str = "", coalescer: Any = None):
        super().__init__(run_id, session_id=session_id, coalescer=coalescer)
        self.created_at = time.time()
        self.finished_at: Optional[float] = None
        # SIGTERM/shutdown 时由清扫钩子翻起：finish 落 interrupted_by_reload 而非 done。
        self.interrupted = False

    # ── 外围一直在用的面（registry / abort / sanitize / shutdown 清扫）────────

    @property
    def run_id(self) -> str:
        return self.id

    @property
    def worker_task(self):
        """驱动任务（``Runtime.start`` 设的 ``run.task``）。from_redis 只读实例无。"""
        return getattr(self, "task", None)

    @property
    def subscribers(self):
        """shutdown 清扫用：给每个在线订阅者队列 put ``None`` 强制关流。"""
        return list(self._subscribers)

    async def is_active(self) -> bool:
        """语义与历史 ChatV2Run 一致：done=False 但驱动任务已死 → 视为不活跃
        （半死 run 不许永久占会话 active 锁把后续请求顶成 409）。任务尚未挂上
        （构造窗口）按活跃处理。"""
        if self.done:
            return False
        t = self.worker_task
        if t is not None and t.done():
            return False
        return True

    async def snapshot(self, replay_from: int = 0) -> Tuple[List[str], bool]:
        idx = max(0, int(replay_from or 0))
        return list(self._log[idx:]), self.done

    # ── finish：内核收尾 + store 标记 + v2_buffer_cursor 尾帧 ────────────────

    async def finish(
        self, status: RunStatus = RunStatus.DONE, *, error: Optional[BaseException] = None
    ) -> None:
        """与内核 ``Run.finish`` 同构，插入产品三件事（历史 ChatV2Run.finish 原语义）：

        1. flush 残段落盘（PersistingCoalescer 在 flush 内已写 store）；
        2. store 标记 done / interrupted_by_reload；
        3. 有 flush 残段时给在线订阅者推 ``v2_buffer_cursor``（**不进 log**——
           订阅者已实时看过残段内容，只需要新的重连游标，进 log 会让重连者收到
           一条陈旧游标帧）。

        内核 FAILED 分支的 Error 事件在此**有意不发**：本阶段 run 里流动的是
        SSE 字符串，类型化 Error 对象会喂坏合并器；错误帧由 generate_response
        自己产出（历史行为）。
        """
        flush_parts = self._coalescer.flush() if self._coalescer is not None else []
        async with self._lock:
            if self.done:
                return
            self._log.extend(flush_parts)
            buf_len = len(self._log)
            self._status = status if status is not RunStatus.RUNNING else RunStatus.DONE
            self._error = error
            subscribers = list(self._subscribers)
            self._subscribers.clear()
            was_interrupted = self.interrupted
        self.finished_at = time.time()
        store = get_run_store()
        if store is not None:
            try:
                if was_interrupted:
                    store.mark_interrupted(self.id)
                else:
                    store.mark_finished(self.id, status="done")
            except Exception:
                logger.exception(
                    "chatv2 store mark_finished/interrupted failed run_id=%s", self.id
                )
        if flush_parts:
            cursor_chunk = (
                "data: "
                + json.dumps(
                    {"type": "v2_buffer_cursor", "replay_from": buf_len}, ensure_ascii=False
                )
                + "\n\n"
            )
            cursor_delivery = Delivery(event=cursor_chunk, cursor=buf_len, replayed=False)
            for q in subscribers:
                try:
                    q.put_nowait(cursor_delivery)
                except Exception:
                    pass
        for q in subscribers:
            try:
                q.put_nowait(None)
            except Exception:
                pass
        self._finished.set()

    # ── reload 后旧 run_id 重连：从 Redis 重建只读实例 ───────────────────────

    @classmethod
    async def from_redis(
        cls,
        run_id: str,
        expect_user_id: Optional[str] = None,
        expect_conversation_id: Optional[str] = None,
    ) -> Optional["KernelChatV2Run"]:
        """进程内已无 owned 实例、Redis 里还有完整 buffer/meta 时重建只读 run。

        终态即 done：``subscribe`` 回放完 log 立即关流（内核对 done run 的自然
        行为，与历史 read-only 实例"回放完即结束"的语义一致）。
        """
        store = get_run_store()
        if store is None:
            return None
        meta = store.get_meta(run_id)
        if not meta:
            return None
        if expect_user_id and meta.user_id != expect_user_id:
            return None
        if expect_conversation_id and meta.conversation_id != expect_conversation_id:
            return None
        inst = cls(run_id, session_id=meta.conversation_id, coalescer=None)
        inst.user_id = meta.user_id
        inst.conversation_id = meta.conversation_id
        inst._log = store.buffer_range(run_id, 0)
        inst._status = RunStatus.DONE
        inst._finished.set()
        inst.created_at = meta.created_at
        inst.finished_at = meta.finished_at
        inst.interrupted = meta.status == "interrupted_by_reload"
        return inst


__all__ = ["KernelChatV2Run", "PersistingChatV2Coalescer"]

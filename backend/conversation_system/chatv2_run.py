"""ChatV2Run —— 进程内 detached streaming run（buffer + subscribers + 可选 redis 持久化）。

从 server.py 抽出的内核 detached-run 抽象：一个进行中的 chat_v2 run 的 in-process 句柄。
worker 往里 append SSE chunk（经 coalescer 合并去重），subscribers 实时收到；断线的
subscriber 可从 buffer 回放。可选注入的 ``ChatV2RunStore``（redis-backed）让 buffer/meta
跨进程存活（reload 后 subscribe_only 重连 / resume）。

``store`` 由宿主产品在启动时经 ``set_run_store()`` 注入；未注入（None）时纯进程内运行，
redis 持久化降级为 no-op（行为与历史 ``_chatv2_store is None`` 分支一致）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Dict, List, Optional, Set, Tuple

from llm_system.stream_coalescer_impl import ChatV2StreamCoalescer, sse_inject_replay_cursor
from conversation_system.chatv2_state_impl import ChatV2RunStore


# 宿主注入的 run 持久化 store（redis-backed）。None = 纯进程内（无跨进程 buffer/meta）。
_store: Optional[ChatV2RunStore] = None


def set_run_store(store: Optional[ChatV2RunStore]) -> None:
    """由宿主产品在启动时注入 ``ChatV2RunStore``（通常 ``ChatV2RunStore(redis_client)``）。

    与历史 server.py 的模块级 ``_chatv2_store`` 语义一致：可选、进程级、启动时一次性设置。
    """
    global _store
    _store = store


def get_run_store() -> Optional[ChatV2RunStore]:
    return _store


class ChatV2Run:
    def __init__(self, user_id: str, conversation_id: str, run_id: str):
        self.user_id = user_id
        self.conversation_id = conversation_id
        self.run_id = run_id
        self.buffer: List[str] = []
        self.subscribers: Set[asyncio.Queue] = set()
        self.done = False
        self.created_at = time.time()
        self.finished_at: Optional[float] = None
        self.worker_task: Optional[asyncio.Task] = None
        self.lock = asyncio.Lock()
        self._coalescer = ChatV2StreamCoalescer()
        # SIGTERM/shutdown 通知本 run 在 finish() 时把状态写成 interrupted_by_reload，而非 done。
        self.interrupted = False
        if _store is not None:
            try:
                _store.create_run(run_id, user_id, conversation_id)
            except Exception:
                logging.getLogger(__name__).exception(
                    "chatv2 store create_run failed run_id=%s", run_id
                )

    async def append(self, chunk: str) -> None:
        parts = self._coalescer.feed(chunk)
        async with self.lock:
            for part in parts:
                self.buffer.append(part)
            buf_len = len(self.buffer)
            subscribers = list(self.subscribers)
        if parts and _store is not None:
            try:
                _store.append_chunks(self.run_id, parts)
            except Exception:
                logging.getLogger(__name__).exception(
                    "chatv2 store append_chunks failed run_id=%s", self.run_id
                )
        live_chunk = sse_inject_replay_cursor(chunk, buf_len)
        for q in subscribers:
            try:
                q.put_nowait(live_chunk)
            except Exception:
                pass

    async def finish(self) -> None:
        flush_parts = self._coalescer.flush()
        async with self.lock:
            for part in flush_parts:
                self.buffer.append(part)
            buf_len = len(self.buffer)
            if self.done:
                return
            self.done = True
            self.finished_at = time.time()
            subscribers = list(self.subscribers)
            was_interrupted = self.interrupted
        if flush_parts and _store is not None:
            try:
                _store.append_chunks(self.run_id, flush_parts)
            except Exception:
                logging.getLogger(__name__).exception(
                    "chatv2 store append_chunks (finish flush) failed run_id=%s", self.run_id
                )
        if _store is not None:
            try:
                if was_interrupted:
                    _store.mark_interrupted(self.run_id)
                else:
                    _store.mark_finished(self.run_id, status="done")
            except Exception:
                logging.getLogger(__name__).exception(
                    "chatv2 store mark_finished/interrupted failed run_id=%s", self.run_id
                )
        if flush_parts:
            cursor = f"data: {json.dumps({'type': 'v2_buffer_cursor', 'replay_from': buf_len}, ensure_ascii=False)}\n\n"
            for q in subscribers:
                try:
                    q.put_nowait(cursor)
                except Exception:
                    pass
        for q in subscribers:
            try:
                q.put_nowait(None)
            except Exception:
                pass

    async def add_subscriber(self, q: asyncio.Queue) -> None:
        async with self.lock:
            self.subscribers.add(q)

    async def remove_subscriber(self, q: asyncio.Queue) -> None:
        async with self.lock:
            self.subscribers.discard(q)

    async def snapshot(self, replay_from: int = 0) -> Tuple[List[str], bool]:
        """复制 buffer 必须在锁外完成：大 buffer 时 list(slice) 很慢，若占锁会阻塞
        get_conversation 里的 is_active() 等短临界区，表现为有 running 时 GET 偶发数百 ms+。"""
        idx = max(0, int(replay_from or 0))
        async with self.lock:
            done = self.done
        # 单线程事件循环下 list() 不 await；此处与 append 交错只会多带几条尾部 chunk，对 SSE replay 可接受。
        return list(self.buffer[idx:]), done

    async def is_active(self) -> bool:
        async with self.lock:
            if self.done:
                return False
            wt = self.worker_task
        # done 仍为 False，但 worker_task 已结束（异常逃逸 / 被取消却没翻 done / 被 GC）——视为已死。
        # 不能再算活跃，否则这种「半死」run 会永久占着会话的 active 锁，把后续 regenerate / 继续生成
        # 全顶成 409（case 2：标志位与真实存活脱节）。worker_task is None 表示 owned run 还在 spawn
        # 途中（worker_task 在创建后才赋值）/ 或 from_redis 只读实例（那条已 done，上面已 return），按活跃处理。
        if wt is not None and wt.done():
            return False
        return True

    @classmethod
    async def from_redis(
        cls,
        run_id: str,
        expect_user_id: Optional[str] = None,
        expect_conversation_id: Optional[str] = None,
    ) -> Optional["ChatV2Run"]:
        """从 Redis 重建一个只读 run 实例（无 worker、无在线 subscribers）。

        用于 server reload 后前端用旧 run_id subscribe_only 重连：进程内已经没有 owned 实例，
        但 Redis 里还有完整 buffer 和 meta；该实例的 snapshot 会一次性返回所有历史 chunks，
        is_active=False，subscribe_stream 回放完即结束。
        """
        if _store is None:
            return None
        meta = _store.get_meta(run_id)
        if not meta:
            return None
        if expect_user_id and meta.user_id != expect_user_id:
            return None
        if expect_conversation_id and meta.conversation_id != expect_conversation_id:
            return None
        inst = cls.__new__(cls)
        inst.user_id = meta.user_id
        inst.conversation_id = meta.conversation_id
        inst.run_id = run_id
        inst.buffer = _store.buffer_range(run_id, 0)
        inst.subscribers = set()
        # 关键：read-only 实例必须 done=True，subscribe_stream 才会回放完 buffer 后立即关流。
        # 若 done=False 会进入 add_subscriber + q.get() 死等——但本实例无 worker 推送，
        # 永远拿不到新 chunks，流也不结束 → 前端 reader 卡住、外层 reconnect loop 不触发。
        # 关流后前端 reader 收 done=true → consumeReader break → 外层 while 看 streamCompleted=false
        # 走 reconnect，下一次 fetch 大概率已能拿到进程内 owned 实例（self_call resume 已 spawn worker）。
        inst.done = True
        inst.created_at = meta.created_at
        inst.finished_at = meta.finished_at
        inst.worker_task = None
        inst.lock = asyncio.Lock()
        inst._coalescer = ChatV2StreamCoalescer()
        inst.interrupted = (meta.status == "interrupted_by_reload")
        return inst


# compat alias：server.py 历史用 _ChatV2Run
_ChatV2Run = ChatV2Run


__all__ = ["ChatV2Run", "_ChatV2Run", "set_run_store", "get_run_store"]

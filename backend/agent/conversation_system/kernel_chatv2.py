"""框架 Run 承载 chat_v2（Run 统一第 6 步接入，第 8+ 步随监护上收持续瘦身）。

chat_v2 的执行/投递/持久化/关停清扫均由框架承担：``runtime.start()`` 起后台任务、
``run.subscribe(from_cursor)`` 只读订阅、``RunStore``（ChatV2RunStore 实现）落
合并日志与终态、``runtime.shutdown()`` 关停清扫。本模块只剩**产品知识**：

- :class:`KernelChatV2Run` —— 框架 Run 的产品子类：chat_v2 外围沿用的属性面
  （``run_id`` / ``worker_task`` / ``subscribers`` / ``is_active`` / ``snapshot``）、
  finish 时补投的 ``v2_buffer_cursor`` 尾帧（产品 SSE 协议）、reload 后旧 run_id
  的 ``from_redis`` 只读重建。

事件形态：run 里流动的"事件"是序列化后的 SSE chunk 字符串（与 RunStore 持久化
形态一致）；run_events 翻 emit 后逐步类型化。

过渡期声明：``from_redis`` 与 ``snapshot`` 仍触框架私有字段（``_log`` /
``_status`` / ``_finished`` / ``_subscribers``）——迁移窗口内的特权访问，框架与
本文件同仓同改。
"""
from __future__ import annotations

from typing_extensions import override
import json
import logging
from typing import Any, List, Optional, Tuple

from flops_agent import Delivery, Run, RunStatus

from .chatv2_state_impl import ChatV2RunStore

logger = logging.getLogger(__name__)


class KernelChatV2Run(Run):
    """chat_v2 的运行把手 = 框架 Run + 产品外围所需的面。

    ``user_id`` / ``conversation_id`` 由 ``chat_stream`` 在 ``runtime.start`` 返回后、
    首个 await 之前补上（框架 ``owner_id`` / ``session_id`` 已有同值；这两个别名
    供存量产品代码沿用，收敛后删）。持久化（create/append/终态标记）与关停打断
    已是框架机制（``store=`` / ``interrupt_for_shutdown``），本类不再重写。
    """

    user_id: str = ""
    conversation_id: str = ""
    continues_turn: bool = False
    _encrypt_kconv: Optional[bytes] = None
    _kconv_protected: bool = False

    @property
    def encrypt_kconv(self) -> Optional[bytes]:
        """In-memory K_conv used to seal live and persisted frames for this run (cleared on teardown)."""
        return self._encrypt_kconv

    @property
    def kconv_protected(self) -> bool:
        """True once K_conv buffer/live sealing has been enabled on this run."""
        return self._kconv_protected

    def install_kconv_protection(self, kconv: bytes) -> None:
        """Seal all coalesced frames entering ``_log`` / Redis buffer with ``kconv`` and retain
        ``kconv`` in memory for live subscriber encryption until ``clear_kconv_protection``."""
        if not isinstance(kconv, (bytes, bytearray)) or len(kconv) != 32:  # pyright: ignore[reportUnnecessaryIsInstance] -- defensive runtime guard
            raise ValueError("K_conv must be 32 bytes")
        key = bytes(kconv)
        self._encrypt_kconv = key
        self._kconv_protected = True
        coalescer = getattr(self, "_coalescer", None)
        setter = getattr(coalescer, "set_protect_frame", None)
        if callable(setter):
            from agent.crypto_system.sse_crypto import protect_kconv_buffer_frame

            def _protect(frame: str) -> str:
                return protect_kconv_buffer_frame(frame, key)

            setter(_protect)

    def clear_kconv_protection(self) -> None:
        """Drop the in-memory K_conv reference once ``run.finish()`` has completed."""
        self._encrypt_kconv = None
        coalescer = getattr(self, "_coalescer", None)
        setter = getattr(coalescer, "set_protect_frame", None)
        if callable(setter):
            setter(None)

    # ── 外围沿用的面（registry / abort / sanitize / shutdown 清扫）──────────

    @property
    def run_id(self) -> str:
        return self.id

    @property
    def worker_task(self):
        """驱动任务（``Runtime.start`` 设的 ``run.task``）。from_redis 只读实例无。"""
        return getattr(self, "task", None)

    @property
    def subscribers(self):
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

    # ── 产品 SSE 协议：finish 时给在线订阅者补投最终重连游标 ─────────────────

    @override
    def _pre_sentinel_deliveries(self, flush_parts: List[Any], buf_len: int) -> List[Delivery]:
        """flush 有残段时补一帧 ``v2_buffer_cursor``：订阅者已实时看过残段内容，
        只差新的重连游标；不进 log（进了会让重连者收到陈旧游标帧）。"""
        if not flush_parts:
            return []
        cursor_chunk = (
            "data: "
            + json.dumps(
                {"type": "v2_buffer_cursor", "replay_from": buf_len}, ensure_ascii=False
            )
            + "\n\n"
        )
        return [Delivery(event=cursor_chunk, cursor=buf_len, replayed=False)]

    # ── reload 后旧 run_id 重连：从 RunStore 重建只读实例 ────────────────────

    @classmethod
    async def from_redis(
        cls,
        store: Optional[ChatV2RunStore],
        run_id: str,
        expect_user_id: Optional[str] = None,
        expect_conversation_id: Optional[str] = None,
    ) -> Optional["KernelChatV2Run"]:
        """进程内已无 owned 实例、store 里还有完整 buffer/meta 时重建只读 run。

        终态即 done：``subscribe`` 回放完 log 立即关流（框架对 done run 的自然行为）。
        构造时**不传 store**——只读重建不该再触发 create_run 覆写 meta。
        """
        if store is None:
            return None
        meta = store.get_meta(run_id)
        if not meta:
            return None
        if expect_user_id and meta.user_id != expect_user_id:
            return None
        if expect_conversation_id and meta.conversation_id != expect_conversation_id:
            return None
        inst = cls(
            run_id,
            session_id=meta.conversation_id,
            owner_id=meta.user_id,
            coalescer=None,
            store=None,
        )
        inst.user_id = meta.user_id
        inst.conversation_id = meta.conversation_id
        inst._log = store.buffer_range(run_id, 0)
        inst._status = RunStatus.DONE
        inst._finished.set()
        inst.created_at = meta.created_at
        inst.finished_at = meta.finished_at
        inst.interrupted = meta.status == "interrupted_by_reload"
        return inst


__all__ = ["KernelChatV2Run"]

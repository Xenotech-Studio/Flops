"""Redis 取消意愿 → 内核 ``run.stop()`` 的转接（Run 统一第 5 步）。

决策背景（RUN_UNIFICATION.md 第 1 条）：取消两边都是「协作式标志 + 检查点」，
真正的差异只是标志存哪 —— 内核存进程内存（``Run._stop_requested``），Flops 存
Redis 键（跨进程、跨设备：手机上点停，Web 那边的 worker 要停）。内核保持中立，
产品负责把 Redis 的意愿搬进来；本模块就是那个搬运工。**不要**给内核 Run 加
cancel_check 回调 —— 打断入口只留 ``run.stop()`` 一个。

用法（step 6 切换后 chat_stream 里）::

    run = runtime.start(session, query)
    bridge = start_cancel_bridge(
        run, lambda: is_conversation_cancelled(user_id, conversation_id)
    )
    ...  # run 结束（任何终态）桥自动收摊，无需手动清理

轮询用同步 redis 调用（is_conversation_cancelled 现状即如此）：单次 EXISTS 微秒级，
0.5s 一次不构成事件循环钉死风险 —— 与现役 cancel_check 每步一探的负载同量级。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: 默认轮询间隔（秒）。前端「停止」到 run 实际开始收尾的最大附加延迟即此值。
DEFAULT_POLL_INTERVAL_SECONDS = 0.5


def start_cancel_bridge(
    run: Any,
    is_cancelled: Callable[[], bool],
    *,
    interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
) -> "asyncio.Task[None]":
    """起一个后台任务盯取消标志：见标志即 ``await run.stop()``，随后退出。

    ``run`` 进入任何终态（DONE / FAILED / STOPPED）桥自动退出 —— 借 ``run.wait()``
    做超时等待，不空转。``is_cancelled`` 抛异常（如 Redis 瞬断）**不视为已取消**：
    误判取消会把跑到一半的工作杀掉且不可恢复，而漏判只是延迟到下个 tick 再看 ——
    记 warning 后维持现状重试。
    """
    return asyncio.create_task(
        _watch(run, is_cancelled, interval_seconds), name=f"cancel-bridge:{getattr(run, 'id', '?')}"
    )


async def _watch(run: Any, is_cancelled: Callable[[], bool], interval_seconds: float) -> None:
    while not run.done:
        try:
            cancelled = bool(is_cancelled())
        except Exception as e:
            logger.warning("cancel bridge probe failed (treated as not-cancelled): %s", e)
            cancelled = False
        if cancelled:
            await run.stop()
            return
        try:
            await asyncio.wait_for(run.wait(), timeout=interval_seconds)
            return  # run 已进终态
        except asyncio.TimeoutError:
            continue


__all__ = ["start_cancel_bridge", "DEFAULT_POLL_INTERVAL_SECONDS"]

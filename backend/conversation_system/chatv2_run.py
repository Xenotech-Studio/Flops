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


# （历史 ChatV2Run 类已退役：行为快照冻结在 tests/test_kernel_chatv2_run.py 的
#   LEGACY_* 基准里，生产由 kernel_chatv2.KernelChatV2Run 承载。本模块只剩
#   run store 的进程级注入点。）



__all__ = ["set_run_store", "get_run_store"]

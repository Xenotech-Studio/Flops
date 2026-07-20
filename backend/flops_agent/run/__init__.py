"""flops_agent.run —— detached streaming run（chat_v2 SSE run 状态）内核抽象。

- ``state``: ``ChatV2RunStore``（redis-backed run 持久化：buffer / meta / active-set）+ ``ChatV2RunMeta``
- ``coalescer``: ``ChatV2StreamCoalescer``（SSE chunk 合并 / patch）+ 相关 helper
- ``run``: ``ChatV2Run``（进程内 detached run：buffer + subscribers；store 经 ``set_run_store`` 注入）

依赖仅标准库 + asyncio；redis 由宿主经 ``ChatV2RunStore`` 构造 + ``set_run_store`` 注入，
kernel 内不含任何产品耦合。
"""
from .state import ChatV2RunMeta, ChatV2RunStore
from .coalescer import (
    ChatV2StreamCoalescer,
    sse_inject_replay_cursor,
    merge_tool_result_chunk,
    apply_tool_result_patches,
    cast_dict,
)
from .run import ChatV2Run, _ChatV2Run, set_run_store, get_run_store

__all__ = [
    "ChatV2RunMeta",
    "ChatV2RunStore",
    "ChatV2StreamCoalescer",
    "sse_inject_replay_cursor",
    "merge_tool_result_chunk",
    "apply_tool_result_patches",
    "cast_dict",
    "ChatV2Run",
    "_ChatV2Run",
    "set_run_store",
    "get_run_store",
]

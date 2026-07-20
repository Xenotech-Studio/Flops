"""Compatibility shim — moved to ``flops_agent.run.coalescer``.

Kept so ``from llm_system.stream_coalescer import ChatV2StreamCoalescer, sse_inject_replay_cursor``
(and the other SSE-merge helpers) keep working after the chat_v2 detached-run kernel extraction.
"""
from flops_agent.run.coalescer import *  # noqa: F401,F403
from flops_agent.run.coalescer import (  # noqa: F401
    ChatV2StreamCoalescer,
    sse_inject_replay_cursor,
    merge_tool_result_chunk,
    apply_tool_result_patches,
    cast_dict,
)

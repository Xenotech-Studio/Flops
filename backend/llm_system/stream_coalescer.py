"""SSE chunk 合并 / patch —— 帧形态是 Flops 与自家前端的约定，属产品层。

历史上被搬进过 ``flops_agent.run.coalescer``，2026-07-22 搬回。内核里对应的抽象是
``flops_agent.engine.execution.Coalescer`` 协议（内核只规定「实时事件 → 日志段」这件事本身）。
"""
from llm_system.stream_coalescer_impl import *  # noqa: F401,F403
from llm_system.stream_coalescer_impl import ChatV2StreamCoalescer  # noqa: F401

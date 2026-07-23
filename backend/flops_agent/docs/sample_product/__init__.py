"""示例产品 —— 一个「把内核跑起来」的最小三层产品，照出还差什么没进内核。

三个文件映射真实部署拓扑（与 Flops 同构）：

- ``server.py``        宿主进程：装配 Runtime、聊天/取消端点、启动恢复、各 seam 实现
- ``local_executor.py`` 执行端：跑在用户机器上的工具执行 + WS 传输 + 打断
- ``frontend.html``    客户端：SSE 消费 + 断线重连游标 + 取消按钮

写这个示例的价值不在示例本身，而在**每一处产品被迫手写的胶水**——那些地方标了
``GAP:``，是「本该内核提供却还没有」的候选。汇总见 ``GAPS.md``。
"""
from .server import (  # noqa: F401
    Agent,
    NotebookMemory,
    SampleRunner,
    ScriptedLLM,
    _ScriptedStream,
    build_runtime,
    handle_chat_request,
)

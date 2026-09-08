"""chat_v2 run 的持久化状态（Redis-backed buffer / meta / active-set）。

历史上这个模块被搬进过 ``flops_agent.run.state`` —— 那是错的：run 的 Redis 键布局、
active-set 语义、buffer 形态全是 Flops 的产品决策，内核不该知道。2026-07-22 搬回产品侧。

内核里对应的实体是 ``flops_agent.engine.execution.Run``（纯内存 + 协议），两者的统一是
另一件正在进行的事，见 conversation_system/flops_runner.py。
"""
from agent.conversation_system.chatv2_state_impl import *  # noqa: F401,F403
from agent.conversation_system.chatv2_state_impl import ChatV2RunMeta, ChatV2RunStore  # noqa: F401  # pyright: ignore[reportUnusedImport]

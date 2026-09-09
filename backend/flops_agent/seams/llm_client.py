"""flops_agent.llm_client —— LLM 流式补全 seam（framework 协议）。

chat_v2 agent loop 每步向 LLM 发一次流式 completion。framework loop 不应硬依赖具体
provider（litellm / OpenAI / …）；它只认这个 ``LLMStreamClient`` 协议，产品层产品
实现并注入。

实现负责：
- wire sanitize（把 completion_kwargs["messages"] 里「位置上找不到 assistant.tool_calls
  锚点」的孤儿 tool 消息转成 assistant 文本，避免 provider 报 400）；
- 首字节前瞬时错误的退避重试（如 DeepSeek "Server disconnected"）；
- 实际的 provider 调用，返回一个「异步可迭代的流对象」（``__aiter__`` / ``__anext__``）。

契约：``asyncio.CancelledError`` **原样上抛**（不吞、不重试）——取消时的收尾（持久化
快照 + 发 cancelled SSE）由调用侧 orchestration 负责，client 无法 yield SSE。
"""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class LLMStreamClient(Protocol):
    async def acompletion(self, **completion_kwargs: Any) -> Any:
        """发起一次流式 completion，返回异步可迭代的流对象（逐 chunk）。

        内部完成 wire sanitize + 瞬时错误退避重试；``CancelledError`` 原样上抛。
        """
        ...


__all__ = ["LLMStreamClient"]

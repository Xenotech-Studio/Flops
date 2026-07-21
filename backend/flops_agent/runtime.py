"""AgentRuntime —— flops_agent 对外的门面对象。

类比：FastAPI 的 ``app``、redis-py 的 ``Redis`` 客户端 —— **构造一次，服务所有请求**。

    # 进程启动时
    runtime = AgentRuntime(llm=my_llm, tools=[get_weather, search])

    # 每个请求
    async for event in runtime.run(messages=[{"role": "user", "content": "..."}]):
        print(event)

宿主产品接入时，把自己的中间件与后端实现注入构造函数，之后每个请求只传上下文：

    runtime = AgentRuntime(llm=..., executor=..., hooks=..., store=..., max_steps=40)
    async for event in runtime.run(context=ctx, cancel_check=is_cancelled):
        yield to_sse(event)

**判据**：注入构造函数的东西必须是无状态的（不记住任何单次请求）；一切随请求变化
的信息走 ``AgentContext``。违反这条就会退化成"每请求 new 一个 runtime"，门面也就
不成其为门面了。
"""
from __future__ import annotations

from typing import Any, AsyncIterator, List, Optional

from .context import AgentContext
from .executor import ToolExecutor
from .hooks import AgentHooks
from .loop import AgentLoop


class AgentRuntime:
    """长生命周期的 agent 运行时。

    Args:
        llm: ``LLMStreamClient`` —— ``acompletion(**kwargs)`` 返回 chunk 异步迭代器。
        tools: 工具列表。可以是普通 Python 可调用对象（签名自动转 schema），
            也可以是 OpenAI 工具 schema dict（或 ``{"schema": ..., "fn": ...}``）。
        store: ``ConversationStore`` —— 会话持久化后端。冷热分层、加密、键布局
            都是它的内部实现，运行时不关心。
        executor: ``ToolExecutor`` —— 自定义工具分发（默认直接调 ``tools`` 里的可调用对象）。
        hooks: ``AgentHooks`` —— 产品中间件。不给就是纯 agent（``NoOpHooks``）。
        model: 模型 id，合并进每次请求（客户端自己钉死模型时可不传）。
        max_steps: 步数上限，-1 = 不限。
        raise_llm_errors: True 时供应商异常原样上抛，交宿主统一分类；
            False（默认）时转成 ``Error`` 事件后终止。
        **completion_kwargs: 透传给每次 ``acompletion`` 的额外参数。
    """

    def __init__(
        self,
        *,
        llm: Any,
        tools: Optional[list] = None,
        store: Any = None,
        executor: Optional[ToolExecutor] = None,
        hooks: Optional[AgentHooks] = None,
        model: Optional[str] = None,
        max_steps: int = -1,
        raise_llm_errors: bool = False,
        **completion_kwargs: Any,
    ):
        self.llm = llm
        self.tools = tools
        self.store = store
        self.executor = executor
        self.hooks = hooks
        self.model = model
        self.max_steps = max_steps
        self.raise_llm_errors = raise_llm_errors
        self.completion_kwargs = completion_kwargs

    def run(
        self,
        context: Optional[AgentContext] = None,
        *,
        messages: Optional[List[dict]] = None,
        cancel_check: Any = None,
    ) -> AsyncIterator[Any]:
        """跑一次 agent，产出 ``flops_agent.events`` 里的事件。

        Args:
            context: 本次运行的 ``AgentContext``（宿主产品用它携带请求维度信息与
                中间件状态）。不传则按 ``messages`` 现造一个。
            messages: 消息列表，就地追加 assistant / tool 轮。``context`` 已带
                messages 时可不传。
            cancel_check: ``async () -> bool``，每步与每次工具分发前探测；
                返回真则产出 ``Cancelled`` 并停止。

        Returns:
            事件的异步迭代器。注意本方法**不是** async def —— 直接返回迭代器，
            调用方 ``async for`` 即可，无需先 await。
        """
        loop = AgentLoop(
            messages=messages,
            tools=self.tools,
            llm=self.llm,
            conversation_store=self.store,
            executor=self.executor,
            hooks=self.hooks,
            model=self.model,
            max_steps=self.max_steps,
            context=context,
            raise_llm_errors=self.raise_llm_errors,
            **self.completion_kwargs,
        )
        return loop.run(cancel_check=cancel_check)

    def with_overrides(self, **kwargs: Any) -> "AgentRuntime":
        """派生一个改了少数配置的新 runtime（如换模型、改步数上限）。

        原 runtime 不变，可安全用于"同一进程内多种 agent 形态"。
        """
        base = {
            "llm": self.llm, "tools": self.tools, "store": self.store,
            "executor": self.executor, "hooks": self.hooks, "model": self.model,
            "max_steps": self.max_steps, "raise_llm_errors": self.raise_llm_errors,
            **self.completion_kwargs,
        }
        base.update(kwargs)
        return AgentRuntime(**base)


__all__ = ["AgentRuntime"]

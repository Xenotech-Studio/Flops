# 7. 扩展框架：工具、Runner、记忆和执行端

先用默认 Runtime。只有当产品确实有不同策略或部署边界时，再换一个 seam 或覆写一个清晰的 Runner 方法。这样通用生命周期仍留在框架，产品代码不会重新实现 Run 循环。

## 普通工具：最少的代码

传入普通函数即可：

```python
from flops_agent import Runtime

async def get_weather(city: str) -> dict:
    return {"city": city, "forecast": "晴"}

runtime = Runtime(llm=my_llm, tools=[get_weather])
```

框架从签名生成 schema，通过默认 `ToolExecutor` 调用函数，并把结果作为 `ToolResult` 发出、写回会话。需要完全控制 schema 时，传 OpenAI 风格 schema，或传 `{"schema": schema, "fn": handler}`。

## Runner：放产品策略的地方

继承 Runner，而不是在外部复制循环。安全门禁的常用覆写点是 `before_tool()`：

```python
from typing import Any
from flops_agent import Runner, ToolGate

class SafeRunner(Runner):
    async def before_tool(self, call: Any) -> ToolGate:
        if call.function.name == "run_command" and "rm -rf" in call.function.arguments:
            return ToolGate.deny({"error": "需要人工确认"})
        return ToolGate.proceed()

runtime = Runtime(llm=my_llm, tools=[run_command], runner=SafeRunner)
```

`deny()` 不执行工具，却把结果交还模型，让模型能换方案。`rewrite()` 用修改后的调用执行；`suspend()` 把本轮挂起。其他常用覆写点是 `build_system_prompt()`（组织人设和记忆）、`visible_tools()`（投影当前可见工具）、`prepare_dispatch()`（调整模型已经请求的一组调用）和 `after_execute()`（工具结果后的交互策略）。

若某一步根本不应请求模型，例如恢复已有工具调用，覆写 `plan_step()` 并返回 `StepPlan.dispatch(calls)`；要立即结束则返回 `StepPlan.finish(reason)`。不要用 `prepare_dispatch()` 凭空插工具，它只在模型已经给出调用时才会执行。

## Agent 与记忆

`Agent` 是“这个助手是谁”，不是基础设施。它可给 Runtime 传入自己的 instructions、模型偏好和 `Memory`：

```python
from flops_agent import Agent, Runtime

class Notes:
    async def recall(self, session, *, query=None) -> str:
        return "用户偏好简短回答。"

    async def remember(self, session) -> None:
        save_summary_somewhere(session)

agent = Agent(name="助手", instructions="回答简短。", memory=Notes())
runtime = Runtime(llm=my_llm, agent=agent)
```

框架在构建请求时调用 `recall()`，并在 Run 收束后后台安排 `remember()`，不让记忆整理延迟用户已看完的回复。存储、召回、加密和保留策略都是产品层职责。

## 上下文压缩：先投影，再决定是否写摘要

长对话不能把每条历史永远塞给模型，但也不该为了省上下文直接毁掉事实历史。框架把两件事拆开：覆写 `Runner.project_messages()` 时做**读时投影**，它只是这一次请求的临时消息列表；需要模型生成摘要时，使用 `flops_agent.engine.compaction` 的 `CompactionPolicy` 规划覆盖范围，并把 `CompactionRecord` 写进产品实现的 `CompactionStore`。

这套组件目前不是 `Runtime(...)` 的一个开关，必须由产品 Runner 或产品的会话编排层接入。产品需要提供模型可用上下文窗口、摘要调用的 LLM 路由、`CompactionStore` 和何时允许落摘要；框架组件负责 CJK 感知估算、保留最近消息、工具调用边界对齐、摘要质量检查与切分规划。不要把摘要覆盖当作删除 `Session.messages`：原始历史仍是可审计、可重新投影的事实。

这也是一个刻意不把代码片段伪装成“一行开启”的地方。当前公开 API 没有一个已经装好以上选择的 `Runtime(compaction=True)`；把任意一个示例参数写成那样都会误导读者。第 4 篇的投影覆写是今天最短的正确入口，完整压缩接线的冗长度已记录为设计观察。

## 远程执行器

当工具必须在另一台机器运行，注入实现 `async execute(call, ctx)` 的 `ToolExecutor`。它可以把调用通过 HTTP/WS 发送给执行端，并用 `ctx.stream_sink({"op": "append", ...})` 回送增量；框架会转成 `ToolResultDelta`。停止时用 Run 的 `on_stop()` 取消远端任务，恢复时利用 `ctx.record_dispatch()` / `ctx.resume_of` 防重发。

`ToolContext` 已经带有 `run_id`、`tool_call_id`、`runtime` 和 `session`；远程适配器可用它们记录自己的任务 id，并在确认 Run 仍在本进程后为其注册停止回调。不要把 WebSocket、设备发现、认证 token 或产品账户对象塞进框架实体：把它们留在执行器适配器或 `Runtime.start(..., context=...)` 的产品上下文中。

工具目录、分包、能力过滤和执行端路由可放在 `ToolRegistry`；完整的 server/执行端边界见下一篇示例。框架只规定调用与生命周期，不规定你的传输、设备发现或账户授权。

下一篇：[示例产品导读](08-worked-example.md)。

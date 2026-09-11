# 3. 流式输出与 SSE：连接可以断，执行不会停

浏览器想要打字机效果，模型想逐 chunk 输出，工具也可能持续输出。直接把模型流转发给 HTTP 看似简单，却有两个问题：客户端一断开，谁继续消费模型？客户端回来后又从哪里补齐？

框架先把工作产物变成类型化事件，再把事件交给 Run。在线订阅者收到细粒度实时事件；Run 同时把可重放的日志保存下来。这就是执行与传输层分开的原因。

## 事件：先处理语义，再处理字节

常见事件包括 `TextDelta`、`ReasoningDelta`、`ToolCallStarted`、`ToolResult`、`LoopFinished`、`Cancelled` 和 `Error`。产品不必根据不稳定的字符串猜测状态：

```python
from flops_agent import TextDelta, ToolResult

async for delivery in run.subscribe():
    event = delivery.event
    if isinstance(event, TextDelta):
        render_text(event.text)
    elif isinstance(event, ToolResult):
        render_tool_result(event.name, event.result)
```

需要只插入产品自己的通知时，发出 `ProductEvent(kind, payload)`。框架会按原顺序传递它，但不会把产品含义塞进通用事件模型。

## 标准 SSE：端点只需一行

`Runtime` 默认装配了生产可用的 `WireCodec`。它把框架事件变成稳定的 snake_case `type`，JSON 编码为 SSE；`runtime.sse_stream()` 正是 HTTP 层的桥接点：

```python
async def sse_response(run, from_cursor: int = 0):
    async for line in runtime.sse_stream(run, from_cursor=from_cursor):
        yield line  # 例如：data: {"type":"text_delta","text":"你好","cursor":1}\n\n
```

实时帧带有服务端给出的 `cursor`。客户端必须存下最后收到的 cursor，断线时把它交回服务端：

```python
async for line in runtime.sse_stream(run, from_cursor=last_cursor):
    yield line
```

不要自行按“收到的帧数”计算 cursor。实时流是原始事件，重连日志可由 `Coalescer` 合并，二者不必一一对应。游标属于日志下标空间，只有服务端知道。

## 重放和实时的细节

`run.subscribe(from_cursor=0)` 会先重放日志，再追实时。`Delivery.replayed` 为 `True` 时，这是补回的历史段，可能已合并；实时投递则为 `False`，保持原始粒度。前端应渲染两者，而不要根据二者的事件数做去重推断。

默认 `PassthroughCoalescer` 不合并，因此小型应用开箱即用。长工具输出可以注入自定义 `Coalescer`，降低重连日志的体积；它必须实现 `feed(event)` 和 `flush()`，框架会负责写日志和在结束时 flush。

## 改 wire 的正确位置

多数产品只需标准 wire；自定义帧用 `ProductEvent` 即可。若要改一类框架帧的形状，继承 `WireCodec`：

```python
from flops_agent import Runtime, WireCodec

class MyCodec(WireCodec):
    def event_to_wire(self, event):
        wire = super().event_to_wire(event)
        if wire and wire["type"] == "text_delta":
            wire["type"] = "delta"
        return wire

runtime = Runtime(llm=my_llm, wire=MyCodec())
```

完整替换协议也可以：注入具有 `event_to_wire`、`to_sse`、`delivery_to_sse` 同名方法的对象。已经是 SSE 字符串的产品事件会原样通过；若那类帧也需要 cursor，产品序列化器必须自行注入。

下一篇：[会话与持久化](04-sessions-and-persistence.md)。

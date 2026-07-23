# flops_agent

一个**服务型 agent 运行时**。宿主应用配置一次（模型怎么调、数据存哪、工具怎么
执行），之后每来一个请求，恢复一场对话、后台跑一轮、把事件流接给传输层。

与「agent 库」的分水岭在三条能力，它们决定了全部设计：

1. **执行不因客户端断开而中止**——后台任务、长工具调用不因用户关标签页就废掉；
2. **多客户端随时接上同一轮执行**，先补历史再追新（多设备、刷新、重连）；
3. **进程重启后能续跑**（热加载、部署滚动）。

这三条排除了「返回一个生成器、谁消费谁驱动」的 CLI 型形态，逼出**执行与订阅分离**：
执行在后台自行推进，订阅者来去自由。

## 最小可跑

下面这段**复制粘贴就能跑**（只用内核自带的 `InMemoryDatabase` + 一个十行的 echo
LLM，其余 seam 全走默认）：

```python
import asyncio
from types import SimpleNamespace as SN
from flops_agent import Runtime, Query, Contributor, InMemoryDatabase

class EchoLLM:                                    # 真实产品换成 litellm 包装
    async def acompletion(self, **req):
        last = next((m["content"] for m in reversed(req["messages"])
                     if m.get("role") == "user"), "")
        async def gen():
            for piece in ("你说了：", last):
                yield SN(choices=[SN(delta=SN(content=piece, reasoning_content=None,
                                              tool_calls=None), finish_reason=None, index=0)],
                         usage=None)
        return gen()

runtime = Runtime(llm=EchoLLM(), database=InMemoryDatabase())

async def main():
    session = await runtime.load_session("demo", owner_id="u1")
    run = runtime.start(session, Query(content="你好", by=Contributor.USER))
    async for delivery in run.subscribe():        # 你的 HTTP 层在这里翻译成 SSE
        print(type(delivery.event).__name__, getattr(delivery.event, "text", ""))

asyncio.run(main())
# → TextDelta 你说了： / TextDelta 你好 / HistoryChanged / LoopFinished
```

没有循环、没有取消/续跑/挂起的样板——那些全在内核里。

## 完整形态

真实产品把每个 seam 换成自己的实现（这里 `MyXxx` 是占位，**下方 `sample_product/`
是完整可跑版**）：

```python
runtime = Runtime(
    llm=MyLLMClient(),          # LLMStreamClient：调供应商、修坑、退避重试
    database=MyDatabase(),      # Database 协议：会话读写（细粒度原语）
    run_store=MyRunStore(),     # RunStore 协议：跨进程/重启存活（断线重连/恢复靠它）
    executor=MyExecutor(),      # ToolExecutor：工具执行（可流式、可打断）
    runner=MyRunner,            # 产品覆写点（继承 Runner）
    tools=TOOLS, model="...",
)
run = runtime.start(session, query, keys=request_keys, context=req)
```

产品只写：seam 实现、Runner 覆写、工具目录。完整可跑的三层示例见
[`sample_product/`](sample_product/)——三个独立进程，`python server.py` 直接跑。

## 概念一览

| 名词 | 是什么 |
|---|---|
| `Runtime` | 基础设施装配 + 起 run 的入口。构建期配一次 |
| `Session` | 一场对话（数据 + 对自身历史的操作，按 id/用户回合寻址） |
| `Query` | 这次调用的「输入」（一次贡献） |
| `Run` | 一轮执行的把手：订阅、按游标重连、打断、查状态 |
| `Runner` | 一轮执行的机器。**每轮一个实例**，产品继承它覆写步骤 |
| `Agent` | 这个助手**是谁**：人设、记忆、工具集 |
| `Event` | 类型化的产出（TextDelta / ToolResult / LoopFinished …） |

seam 协议（产品实现、内核注入）：`LLMStreamClient` / `Database` / `RunStore` /
`ConversationStore` / `ToolExecutor` / `Coalescer` / `Memory`。

## 文档地图

- **[ARCHITECTURE.md](ARCHITECTURE.md)** —— 设计依据：每个名词为什么存在、
  内核拥有什么 vs 宿主注入什么、扩展点、加密边界、演进纪律、已知缺口。
- **[sample_product/](sample_product/)** —— 三个独立进程的最小产品
  （server / local_executor / frontend），只靠 wire 通信，各自 `python xxx.py`
  直接跑；[`GAPS.md`](sample_product/GAPS.md) 记录写示例照出的内核缺口。

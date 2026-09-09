# flops_agent

一个**服务型 agent 运行时**。产品层应用配置一次（模型怎么调、数据存哪、工具怎么
执行），之后每来一个请求，恢复一场对话、后台跑一轮、把事件流接给传输层。

与「agent 库」的分水岭在三条能力，它们决定了全部设计：

1. **执行不因客户端断开而中止**——后台任务、长工具调用不因用户关标签页就废掉；
2. **多客户端随时接上同一轮执行**，先补历史再追新（多设备、刷新、重连）；
3. **进程重启后能续跑**（热加载、部署滚动）。

这三条排除了「返回一个生成器、谁消费谁驱动」的 CLI 型形态，逼出**执行与订阅分离**：
执行在后台自行推进，订阅者来去自由。

## 最小可跑

给个 DeepSeek key 就能跑——LLM 客户端和内存数据库都是框架**自带**的
（`pip install "flops-agent[providers]"` 装上 httpx）：

```python
import asyncio
from flops_agent import (
    Runtime, Query, Contributor, InMemoryDatabase, SampleDeepseekClient,
)

deepseek_client = SampleDeepseekClient(api_key="sk-...")   # 默认对接 DeepSeek

runtime = Runtime(
    llm=deepseek_client,
    database=InMemoryDatabase(),                   # 其余 seam 全走默认
)

async def main():
    session = await runtime.load_session("demo", owner_id="u1")
    run = runtime.start(session, Query(content="用一句话说你是谁", by=Contributor.USER))
    async for delivery in run.subscribe():         # 你的 HTTP 层在这里翻译成 SSE
        print(type(delivery.event).__name__, getattr(delivery.event, "text", ""))

asyncio.run(main())
# → TextDelta … / HistoryChanged / LoopFinished
```

没有循环、没有取消/续跑/挂起的样板——那些全在框架里。`SampleDeepseekClient`
是「最短可用路径」（名字里的 Sample 即此意）；真实生产往往用 litellm 之类做多
供应商路由，那时自己实现 `LLMStreamClient` 协议即可。换 `base_url` + `model`
就能对接任意 OpenAI 兼容端点。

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
| `Agent` | 这个助手**是谁**：人设、记忆 |
| `Event` | 类型化的产出（TextDelta / ToolResult / LoopFinished …） |

称呼：本包叫**框架**，嵌它的那一层叫**产品层**（本仓库里就是 Flops）。文档与注释里这两个词固定不换，
不用内核 / 宿主 / 产品侧等同义写法。

seam 协议（产品层实现、框架注入）：`LLMStreamClient` / `Database` / `RunStore` /
`ConversationStore` / `ToolExecutor` / `Coalescer` / `Memory` / `DispatchLedger`。
工具跑在用户机器上时的投递协议与 server 侧投递中枢（派发 / 去重 / 暂存 / ack / 重启续派）
在 `flops_agent.executor`，传输与设备目录由产品层接线。

## 文档地图

- **[ARCHITECTURE.md](ARCHITECTURE.md)** —— 设计依据：每个名词为什么存在、
  框架拥有什么 vs 产品层注入什么、扩展点、加密边界、演进纪律（待办另见 TODO.md）。
- **[sample_product/](sample_product/)** —— 三个独立进程的最小产品
  （server / local_executor / frontend），只靠 wire 通信，各自 `python xxx.py`
  直接跑。
- **[TODO.md](TODO.md)** —— 框架演进的**唯一待办**：新增能力 / 产品→框架对齐 /
  文档欠账 / 非缺口澄清。别处只指向它，不复列。

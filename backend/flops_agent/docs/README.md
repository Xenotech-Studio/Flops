# flops_agent

一个**服务型 agent 运行时**。宿主应用配置一次（模型怎么调、数据存哪、工具怎么
执行），之后每来一个请求，恢复一场对话、后台跑一轮、把事件流接给传输层。

与「agent 库」的分水岭在三条能力，它们决定了全部设计：

1. **执行不因客户端断开而中止**——后台任务、长工具调用不因用户关标签页就废掉；
2. **多客户端随时接上同一轮执行**，先补历史再追新（多设备、刷新、重连）；
3. **进程重启后能续跑**（热加载、部署滚动）。

这三条排除了「返回一个生成器、谁消费谁驱动」的 CLI 型形态，逼出**执行与订阅分离**：
执行在后台自行推进，订阅者来去自由。

## 快速上手

```python
from flops_agent import Runtime, Runner, Query, Contributor

# 构建期：配一次（seam 换成你的实现即可）
runtime = Runtime(
    llm=MyLLMClient(),          # LLMStreamClient：调供应商、修坑、退避重试
    database=MyDatabase(),      # Database 协议：会话读写（细粒度原语）
    run_store=MyRunStore(),     # RunStore 协议：跨进程/重启存活
    executor=MyExecutor(),      # ToolExecutor：工具执行（可流式、可打断）
    runner=MyRunner,            # 产品覆写点（继承 Runner）
    tools=TOOLS, model="...",
)

# 请求期：一行起 run，订阅它的流
async def chat(session_id, text):
    session = await runtime.load_session(session_id, owner_id=user_id)
    run = runtime.start(session, Query(content=text, by=Contributor.USER))
    async for delivery in run.subscribe(from_cursor=replay_from):
        yield delivery          # 你的 HTTP 层翻译成 SSE
```

没有循环、没有取消/续跑/挂起的样板——那些全在内核里。产品只写：seam 实现、
Runner 覆写、工具目录。完整可跑的三层示例见 [`sample_product/`](sample_product/)。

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

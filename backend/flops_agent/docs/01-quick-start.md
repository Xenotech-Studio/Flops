# 1. 五分钟跑起一个 agent

先得到一个能工作的 agent，再解释它为何要有那么多部件。这个例子会请求一个 OpenAI 兼容的流式模型；框架随包提供的 `SampleDeepseekClient` 默认连 DeepSeek。

## 安装

在仓库根目录执行：

```bash
pip install -e "backend/flops_agent[providers]"
export DEEPSEEK_API_KEY='你的 key'
```

创建 `hello.py`：

```python
import asyncio
import os

from flops_agent import Runtime, SampleDeepseekClient


runtime = Runtime(
    llm=SampleDeepseekClient(os.environ["DEEPSEEK_API_KEY"]),
    model="deepseek-chat",
)


async def main() -> None:
    async for event in runtime.ask("用一句中文介绍你自己"):
        text = getattr(event, "text", None)
        if text:
            print(text, end="", flush=True)


asyncio.run(main())
```

运行 `python hello.py`。你会看到文字逐段出现。`ask()` 是一次性问答的便利入口：它在内部创建临时 `Session`、启动 `Run`，但只把事件交给你。它适合命令行和原型；浏览器或 API 服务接下来应使用 `start()`，因为它还需要重连游标和取消把手。

没有 DeepSeek key 也可以先验证完整离线路径：

```bash
python backend/flops_agent/docs/sample_product/server.py
```

它默认使用脚本化模型，展示文本、工具、安全门禁和记忆；设置 `DEEPSEEK_API_KEY` 后同一文件还会真正请求模型。

## 从脚本变成服务

服务只在启动时创建一次 `Runtime`。每个请求加载会话、启动一轮，再订阅这一轮：

```python
from flops_agent import Contributor, InMemoryDatabase, Query, Runtime

runtime = Runtime(llm=my_llm, database=InMemoryDatabase(), tools=[get_weather])


async def chat(session_id: str, user_id: str, text: str):
    session = await runtime.load_session(session_id, owner_id=user_id)
    run = runtime.start(session, Query(content=text, by=Contributor.USER))
    async for delivery in run.subscribe():
        yield delivery
```

`my_llm` 只需要实现 `async acompletion(**kwargs)` 并返回异步 chunk 流。`get_weather` 可以是普通同步或异步 Python 函数；框架会从函数签名生成工具 schema 并用默认执行器调用它。

此时你已经看到了框架最重要的形状：`start()` 立即返回，`subscribe()` 只是观察。下一篇解释为什么这不是一个普通的 async generator。

## 常见的第一个坑

不要在每个 HTTP 请求里 `Runtime(...)` 一次。它持有无状态、可复用的基础设施配置；单轮变化的数据属于 `Session`、`Query` 和 `Run`。每请求新建 Runtime 会让取消、运行登记和共享存储接线失去意义。

下一篇：[核心概念](02-core-concepts.md)。

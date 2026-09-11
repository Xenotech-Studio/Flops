# 8. 示例产品导读

前面每篇都在描述同一个小产品。它的源代码在 [sample_product/](sample_product/)；阅读顺序不是按文件名猜，而是按这一页走。

## 先跑它

从仓库根目录：

```bash
python backend/flops_agent/docs/sample_product/server.py
python backend/flops_agent/docs/sample_product/local_executor.py
```

第一个命令默认使用确定性的 `ScriptedLLM`，所以不需要网络或 API key；设置 `DEEPSEEK_API_KEY` 后还会展示真实模型调用。第二个命令是独立的执行端 self-demo。`frontend.html` 是 SSE 消费、保存 cursor、重连和取消按钮的最小浏览器端示意，不需要也不应 import Python server。

这里的“示例产品”有三个角色，不是已经绑定端口的完整 Web 应用：`server.py` 是可运行的进程内 server 演示，`local_executor.py` 是可运行的执行端演示，HTML 假定产品已经实现 `/chat` 和 `/cancel`。把它们接成真实的 HTTP/WS 三进程部署，正是产品层需要补上的传输与认证工作。

## 将概念对回代码

`server.py` 的 `build_runtime()` 是第 1、2 篇的启动装配点：它选择 LLM、`InMemoryDatabase`、`InMemoryRunStore`、工具 schema、执行器和 `SampleRunner`。真实产品只应在这里替换部署事实。

`handle_chat_request()` 是第 3 篇的正确端点形状：加载 `Session`，将 HTTP 输入翻成 `Query`，调用 `runtime.start()`，然后 `async for line in runtime.sse_stream(run)`。端点没有 agent 循环；连接断开也不影响 Run。

它没有实现“带旧 `run_id` 的重连端点”：演示的 `handle_chat_request()` 总是发起新 Run，`frontend.html` 则只展示浏览器怎样保存实时 cursor。这是有意不伪造完整传输层，而不是框架已经自动完成 run 路由。要加入重连，产品需要认证 run、在本 worker 找到活 Run 或实施共享路由，并采用第 3 篇说明的回放游标策略。

`SampleRunner.before_tool()` 是第 7 篇的策略扩展示例。它在 `ToolExecuting` 之前拒绝危险命令；拒绝会作为工具结果交还模型，而不是把安全判断塞进执行器之后。

`ExecutorAdapter` 是 server 侧 `ToolExecutor` seam。为了单文件可跑，它内联模拟执行并通过 `ctx.stream_sink` 产生输出；其注释说明换成 WebSocket 转发时唯一需要替换的位置。`local_executor.py` 则展示真正执行端应认的 `run_tool`、`tool_delta` 与 `cancel_tool` 消息形状；它没有和 `server.py` 建立真实的 socket 连接。

`NotebookMemory` 和 `Agent(...)` 演示身份与记忆：读取进入 system prompt，写入在收尾后后台进行。

`on_startup()` 故意保留一个空的 `resume` 钩子。恢复时如何取得密钥、从哪个入口重启是部署事实，示例不假装知道答案；请按第 6 篇接入自己的实现。

## 用它作为你的起点

先复制 `build_runtime()` 的装配形状和 `handle_chat_request()` 的端点形状，随后逐项替换：内存数据库 → 你的 Database，内存 RunStore → 共享 RunStore，内联执行器 → 远程 ToolExecutor，脚本化 LLM → 你的 `LLMStreamClient`。每换一项，都保留框架的 `start → subscribe/SSE` 主线。

不要把示例中 `InMemoryDatabase`、`InMemoryRunStore` 或 `SafetyInspector` 的简短实现原样带到生产。它们分别只证明协议语义、运行生命周期和门禁位置；生产存储、鉴权、审计规则以及 HTTP/WS 传输仍是产品层责任。

示例的回归测试位于 `backend/tests/test_sample_product.py`；它确保示例一直与公开 API 同步。

回到：[文档首页](README.md)。

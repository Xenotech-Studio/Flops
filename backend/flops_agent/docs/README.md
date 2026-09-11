# flops_agent 文档

`flops_agent` 面向的是要把 agent 作为服务运行的人。它不只是“调一次模型并 yield 文本”：用户刷新页面、另一台设备接入、工具跑很久、用户取消、进程重启，都是正常路径。

请按下面顺序阅读。后面的文章只假定你读过前面的文章；每篇都从一个实际问题开始，并继续使用同一个 `sample_product`。

1. [快速开始：五分钟跑起一个 agent](01-quick-start.md) — 安装、启动、订阅第一轮输出。
2. [核心概念：为什么需要 Run、Session、Runner 和 Runtime](02-core-concepts.md) — 建立框架的心智模型。
3. [流式输出与 SSE：连接可以断，执行不会停](03-streaming-and-sse.md) — 事件、游标、重连和标准 wire。
4. [会话与持久化：把历史当作可演进的数据](04-sessions-and-persistence.md) — `Database`、细粒度写入和 `RunStore`。
5. [取消、挂起与续答](05-cancellation-and-suspension.md) — 停止运行、人在回路、回合外新输入。
6. [重启恢复：进程死后怎样继续](06-recovery.md) — 关停、恢复编排与产品层恢复钩子。
7. [扩展框架：工具、Runner、记忆和执行端](07-extending.md) — 该在哪里放产品策略。
8. [示例产品导读](08-worked-example.md) — 把前面所有概念映射回三个可独立理解的产品角色。

如果你要看正在进行的框架工作，请只看 [TODO.md](TODO.md)；它是唯一待办来源，本系列不会复制其中的条目。

## 这套文档的边界

这里的“框架”指 `flops_agent`，嵌入它的应用叫“产品层”。判断一项能力是否应该进框架的标准是：**不做 Flops 的第三方 agent 是否也需要它？** 需要的运行机制属于框架；产品的 HTTP 路由、账户、工具目录、模型供应商选择和安全尺度属于产品层。

旧的 `ARCHITECTURE.md` 和 `RECOVERY.md` 已被这条阅读路径吸收：概念与边界分别进入第 2、4、7 篇，恢复配方进入第 6 篇。示例代码仍在 [sample_product/](sample_product/)，并由测试覆盖。

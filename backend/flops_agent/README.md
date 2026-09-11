# flops_agent

`flops_agent` 是一个服务型 agent 框架：把一次对话的执行、事件流、SSE、取消、挂起、持久化和重启恢复放在同一个可复用的运行时中。产品层只接入自己的模型、存储、工具和策略。

从零开始请按顺序阅读 [文档首页](docs/README.md)。最快的路径是 [五分钟快速开始](docs/01-quick-start.md)。

安装开发版：

```bash
pip install -e "backend/flops_agent[providers]"
```

框架的待办只有一份：[docs/TODO.md](docs/TODO.md)。

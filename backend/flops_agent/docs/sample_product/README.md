# sample_product

这是文档系列的可运行参照，不是另一个框架。请先按 [上层文档的阅读顺序](../README.md) 理解概念，再读 [示例产品导读](../08-worked-example.md)。

- `server.py`：产品 server 如何装配 Runtime、启动 Run、输出 SSE；默认离线脚本化演示，`DEEPSEEK_API_KEY` 存在时可真连模型。
- `local_executor.py`：执行端独立进程的协议形状和取消 self-demo。
- `frontend.html`：客户端如何保存服务端 cursor、消费 SSE 和请求取消；它假定产品已实现对应 HTTP 端点。

在仓库根目录运行：

```bash
python backend/flops_agent/docs/sample_product/server.py
python backend/flops_agent/docs/sample_product/local_executor.py
```

三个文件刻意不通过 Python import 彼此耦合；真实部署中它们也可以是不同服务或仓库。当前示例把 server 与执行端分别做成可运行的 self-demo，HTTP/WS 传输接线留给产品层。

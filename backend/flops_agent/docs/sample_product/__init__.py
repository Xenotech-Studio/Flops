"""示例产品 —— 三个独立进程，映射真实部署拓扑（与 Flops 同构）：

- ``server.py``         产品层：装配 Runtime、聊天/取消端点、启动恢复、各 seam 实现
- ``local_executor.py`` 执行端：工具跑在用户机器上，WS 收 dispatch / 回传 / 打断
- ``frontend.html``     客户端：SSE 消费 + 断线重连游标 + 取消按钮

三者**不 Python 相互 import**，只靠 HTTP/WS 通信（每个都 ``python xxx.py`` 直接跑）。
写这个示例的价值在照出「产品被迫手写机制」的每处缝，标了 ``GAP:``，汇总见 ../TODO.md。
"""

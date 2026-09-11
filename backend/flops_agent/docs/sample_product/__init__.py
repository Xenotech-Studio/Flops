"""示例产品 —— 三个独立角色，映射真实部署拓扑：

- ``server.py``         产品层：装配 Runtime、聊天/取消端点、启动恢复、各 seam 实现
- ``local_executor.py`` 执行端：工具跑在用户机器上，WS 收 dispatch / 回传 / 打断
- ``frontend.html``     客户端：SSE 消费 + 断线重连游标 + 取消按钮

三者**不 Python 相互 import**，真实部署时只靠 HTTP/WS 通信。server 与执行端各有
可运行 self-demo；HTTP/WS 接线由产品层提供。
阅读入口和逐文件导读见 ``../08-worked-example.md``；框架待办只见 ``../TODO.md``。
"""

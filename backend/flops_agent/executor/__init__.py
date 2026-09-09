"""执行端（工具跑在用户机器上）的框架部分：投递协议与 server 侧投递中枢。

传输（WebSocket / 其它）、设备目录、路由决策是产品层的部署事实；这里只有与传输无关
的机制：说什么（:mod:`protocol`）、怎么等结果 / 去重 / 暂存 / 确认（:mod:`link`）。
派发登记与重启续派在 ``engine.runner`` 与 ``seams.run_store``。
"""
from . import protocol
from .link import DispatchLedger, ExecutorLink, InMemoryDispatchLedger, default_translate

__all__ = ["protocol", "DispatchLedger", "ExecutorLink", "InMemoryDispatchLedger", "default_translate"]

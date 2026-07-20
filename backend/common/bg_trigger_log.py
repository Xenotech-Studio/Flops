"""自主触发(executor 后台任务→空闲起 run)专用文件日志。

这条路跑在 executor WS 任务里，没有 session log 上下文，普通 logger 只到
stdout/终端、排查不便；单独落 logs/bg_trigger.log，决策每步都记。

原先 server.py 与 tools/__init__.py 各存一份逐字相同的副本，此处合并为单一来源。
"""

from __future__ import annotations

import logging
import os


def make_bg_trigger_logger() -> "logging.Logger":
    lg = logging.getLogger("flops.bg_trigger")
    lg.setLevel(logging.INFO)
    lg.propagate = False
    if not lg.handlers:
        try:
            os.makedirs("logs", exist_ok=True)
            h = logging.FileHandler(os.path.join("logs", "bg_trigger.log"), encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
            lg.addHandler(h)
        except Exception:
            pass
    return lg


# 单一共享实例：logger name 固定 "flops.bg_trigger"，handler 幂等，多处 import 得到同一 logger。
bg_trigger_log = make_bg_trigger_logger()

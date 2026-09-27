"""TEMP-PROBE（有界解密验收，测完即删）：静默期分段 + load_merged_conversation 内部拆解。

生产服务器的应用日志只到 screen stdout，翻不回历史；这里单独落
logs/bdecrypt_probe.log，便于按 request_id 对齐各段耗时。
"""

from __future__ import annotations

import logging

from .paths import logs_dir


def _make() -> "logging.Logger":
    lg = logging.getLogger("flops.bdprobe")
    lg.setLevel(logging.INFO)
    lg.propagate = False
    if not lg.handlers:
        try:
            h = logging.FileHandler(str(logs_dir() / "bdecrypt_probe.log"), encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s pid=%(process)d %(message)s", datefmt="%H:%M:%S"))
            lg.addHandler(h)
        except Exception:
            pass
    return lg


bdprobe = _make()

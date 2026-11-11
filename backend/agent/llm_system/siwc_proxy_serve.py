#!/usr/bin/env python3
"""起本机 SIWC 代理（``agent.llm_system.siwc_proxy``）。

    cd /home/ubuntu/flowseries/Flops/backend
    python3 agent/llm_system/siwc_proxy_serve.py            # 前台
    screen -dmS flops-siwc python3 agent/llm_system/siwc_proxy_serve.py   # 常驻

端口见 ``siwc_proxy.proxy_port()``（``FLOPS_SIWC_PROXY_PORT`` / ``config.SIWC_PROXY_PORT`` / 8791）。
端口已被占用时：先探 ``/healthz`` —— 是本代理就直接复用（退出码 0，可重复调用不出错），
是别的进程才报错退出（退出码 1）。
"""
from __future__ import annotations

import socket
import sys
from pathlib import Path
from typing import Any, Dict, cast

#: 直接按文件路径跑（而非 -m）时，sys.path[0] 是本文件所在目录；补上 backend/ 与仓库根
#: （``import config`` 要）两条，import 才解析得开。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
for _p in (str(_BACKEND_DIR.parent), str(_BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import httpx  # noqa: E402  —— 须在 sys.path 补齐之后
import uvicorn  # noqa: E402

from agent.llm_system.siwc_proxy import PROXY_HOST, app, proxy_port  # noqa: E402


def _port_taken(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex((PROXY_HOST, port)) == 0


def _is_our_proxy(port: int) -> bool:
    try:
        resp = httpx.get(f"http://{PROXY_HOST}:{port}/healthz", timeout=3.0, trust_env=False)
    except httpx.HTTPError:
        return False
    if resp.status_code != 200:
        return False
    try:
        payload = resp.json()
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    return cast(Dict[str, Any], payload).get("service") == "flops-siwc-proxy"


def main() -> int:
    port = proxy_port()
    if _port_taken(port):
        if _is_our_proxy(port):
            print(f"✔ SIWC 代理已在 {PROXY_HOST}:{port} 运行，复用。")
            return 0
        print(f"[FAIL] {PROXY_HOST}:{port} 被别的进程占用，不是 SIWC 代理。", file=sys.stderr)
        return 1
    print(f"SIWC 代理启动：http://{PROXY_HOST}:{port}/v1")
    uvicorn.run(app, host=PROXY_HOST, port=port, log_level="info", access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

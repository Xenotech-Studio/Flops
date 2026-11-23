"""``python -m subsystems.port_relay_system`` —— 启动独立端口转发中继。"""
from __future__ import annotations

import argparse

import uvicorn

from .protocol import HEADER_BYTES, MAX_CONTROL_BYTES, MAX_DATA_PAYLOAD
from .service import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="Flops port-forward relay")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18480)
    args = parser.parse_args()
    uvicorn.run(
        create_app(),
        host=args.host,
        port=args.port,
        ws="websockets",
        ws_max_size=max(HEADER_BYTES + MAX_DATA_PAYLOAD, MAX_CONTROL_BYTES),
        ws_ping_interval=20.0,
        ws_ping_timeout=20.0,
        proxy_headers=True,
        log_level="info",
    )


if __name__ == "__main__":
    main()

"""端口转发中继的线协议：常量、上限、二进制数据帧编解码。

Core 一侧（FlopsDesktop/python_core/portfwd/wire.py）有一份逐字节相同的实现——两个仓库
不共享 Python 包，改这里必须同步改那边（两边测试各自固定了帧格式）。

一条中继会话 = 一条 WebSocket：
  - 文本帧：JSON 控制消息（hello / export / import / open / credit / close …），单条 ≤ MAX_CONTROL_BYTES。
  - 二进制帧：``0x01 | stream_id(u32 BE) | payload``，payload ≤ MAX_DATA_PAYLOAD。

流控是逐流的信用窗口（同 HTTP/2）：每个方向初始 STREAM_WINDOW 字节，发送方只能发
「已获信用」以内的字节，接收方把数据写进本机 socket 之后再回 ``credit``。中继按方向记账，
超窗即判违约、关流——中继内存因此有界于 窗口 × 流数。
"""
from __future__ import annotations

import struct
from typing import Optional, Tuple

PROTOCOL_VERSION = 1
SESSION_PATH = "/portfwd/v1/session"

DATA_FRAME = 0x01
_HEADER = struct.Struct(">BI")
HEADER_BYTES = _HEADER.size

MAX_DATA_PAYLOAD = 32 * 1024
MAX_CONTROL_BYTES = 4096
STREAM_WINDOW = 256 * 1024
MAX_STREAM_ID = 0xFFFFFFFF

# 中继侧硬上限（hello_ok 里下发给 Core，Core 自己的上限只能更紧）。
MAX_SESSIONS_TOTAL = 512
MAX_SESSIONS_PER_USER = 8
MAX_EXPORTS_PER_DEVICE = 4
MAX_GRANTS_PER_DEVICE = 8
MAX_STREAMS_PER_GRANT = 32
MAX_STREAMS_PER_SESSION = 64
MAX_OPENS_PER_SECOND = 32

HELLO_TIMEOUT_S = 10.0
IDLE_TIMEOUT_S = 45.0
GRANT_TTL_S = 60.0
REVALIDATE_INTERVAL_S = 10.0
SEND_TIMEOUT_S = 10.0
OPEN_TIMEOUT_S = 15.0


def encode_data(stream_id: int, payload: bytes) -> bytes:
    if not 0 < stream_id <= MAX_STREAM_ID:
        raise ValueError("stream id out of range")
    if len(payload) > MAX_DATA_PAYLOAD:
        raise ValueError("payload too large")
    return _HEADER.pack(DATA_FRAME, stream_id) + payload


def decode_data(frame: bytes) -> Optional[Tuple[int, bytes]]:
    """坏帧（类型不对、太短、超长、流号 0）一律返回 None，由调用方判协议错误。"""
    if len(frame) < HEADER_BYTES or len(frame) > HEADER_BYTES + MAX_DATA_PAYLOAD:
        return None
    kind, stream_id = _HEADER.unpack_from(frame)
    if kind != DATA_FRAME or stream_id == 0:
        return None
    return stream_id, bytes(frame[HEADER_BYTES:])


__all__ = [
    "PROTOCOL_VERSION", "SESSION_PATH", "DATA_FRAME", "HEADER_BYTES", "MAX_DATA_PAYLOAD",
    "MAX_CONTROL_BYTES", "STREAM_WINDOW", "MAX_STREAM_ID", "MAX_SESSIONS_TOTAL",
    "MAX_SESSIONS_PER_USER", "MAX_EXPORTS_PER_DEVICE", "MAX_GRANTS_PER_DEVICE",
    "MAX_STREAMS_PER_GRANT", "MAX_STREAMS_PER_SESSION", "MAX_OPENS_PER_SECOND",
    "HELLO_TIMEOUT_S", "IDLE_TIMEOUT_S", "GRANT_TTL_S", "REVALIDATE_INTERVAL_S",
    "SEND_TIMEOUT_S", "OPEN_TIMEOUT_S", "encode_data", "decode_data",
]

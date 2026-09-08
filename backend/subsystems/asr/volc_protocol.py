"""火山引擎 sauc(豆包流式语音识别)WebSocket 二进制帧协议。

帧布局(所有整数大端):
    [4B header] [可选 4B sequence(int32)] [4B payload_size(uint32)] [payload]

header:
    byte0 = (protocol_version=0b0001 << 4) | (header_size=0b0001)   # header_size 单位 ×4 字节
    byte1 = (message_type << 4) | flags
    byte2 = (serialization << 4) | compression
    byte3 = 0x00 保留

flags 决定 sequence 字段是否存在:0b0001/0b0011 存在(0b0011 为负=最后一包),
0b0000/0b0010 不存在(0b0010 标记最后一包)。
错误帧(message_type=0b1111)布局不同:sequence 位置是 uint32 错误码。

协议来源:火山官方文档(volcengine.com/docs/6561/1354869)及官方 Python demo,
字节布局与社区实现(doubao-speech、xiaozhi-esp32-server)交叉核对。
"""
from __future__ import annotations

import gzip
import json
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, cast

def _empty_dict() -> Dict[str, Any]:
    return {}


PROTOCOL_VERSION = 0b0001
HEADER_SIZE_UNITS = 0b0001  # 1 × 4 字节

MSG_TYPE_FULL_CLIENT = 0b0001   # 客户端→服务端:JSON 配置
MSG_TYPE_AUDIO_ONLY = 0b0010    # 客户端→服务端:音频
MSG_TYPE_FULL_SERVER = 0b1001   # 服务端→客户端:识别结果
MSG_TYPE_ERROR = 0b1111         # 服务端→客户端:错误

FLAG_NO_SEQ = 0b0000
FLAG_POS_SEQ = 0b0001
FLAG_LAST_NO_SEQ = 0b0010
FLAG_NEG_SEQ = 0b0011           # 有 sequence 且为负 = 最后一包

SERIAL_NONE = 0b0000
SERIAL_JSON = 0b0001

COMPRESS_NONE = 0b0000
COMPRESS_GZIP = 0b0001


def pack_frame(
    msg_type: int,
    flags: int,
    payload: bytes,
    *,
    serialization: int = SERIAL_NONE,
    compression: int = COMPRESS_GZIP,
    sequence: Optional[int] = None,
) -> bytes:
    """打包一帧。payload 传原始字节,gzip 在此处统一做(每帧单独压缩)。"""
    if compression == COMPRESS_GZIP:
        payload = gzip.compress(payload)
    buf = bytearray()
    buf.append((PROTOCOL_VERSION << 4) | HEADER_SIZE_UNITS)
    buf.append(((msg_type & 0xF) << 4) | (flags & 0xF))
    buf.append(((serialization & 0xF) << 4) | (compression & 0xF))
    buf.append(0x00)
    if flags in (FLAG_POS_SEQ, FLAG_NEG_SEQ):
        if sequence is None:
            raise ValueError("flags 要求 sequence 字段但未提供")
        buf += struct.pack(">i", sequence)
    buf += struct.pack(">I", len(payload))
    buf += payload
    return bytes(buf)


def build_full_client_request(config: Dict[str, Any], *, sequence: int = 1) -> bytes:
    """连接后第一帧:JSON 配置(gzip + JSON 序列化标记)。"""
    payload = json.dumps(config, ensure_ascii=False).encode("utf-8")
    return pack_frame(
        MSG_TYPE_FULL_CLIENT,
        FLAG_POS_SEQ,
        payload,
        serialization=SERIAL_JSON,
        compression=COMPRESS_GZIP,
        sequence=sequence,
    )


def build_audio_frame(pcm: bytes, *, sequence: int, is_last: bool = False) -> bytes:
    """音频帧。最后一包 sequence 取负、flags=0b0011(payload 可为空字节)。"""
    flags = FLAG_NEG_SEQ if is_last else FLAG_POS_SEQ
    seq = -abs(sequence) if is_last else sequence
    return pack_frame(
        MSG_TYPE_AUDIO_ONLY,
        flags,
        pcm,
        serialization=SERIAL_NONE,
        compression=COMPRESS_GZIP,
        sequence=seq,
    )


@dataclass
class ServerFrame:
    """解析后的服务端帧。kind: result / error / other。"""

    kind: str
    sequence: Optional[int] = None
    is_last: bool = False
    payload: Dict[str, Any] = field(default_factory=_empty_dict)
    error_code: Optional[int] = None
    error_message: str = ""

    @property
    def result(self) -> Dict[str, Any]:
        r = self.payload.get("result")
        return cast(Dict[str, Any], r) if isinstance(r, dict) else {}


def parse_server_frame(data: bytes) -> ServerFrame:
    """解析服务端帧(full server response / error)。"""
    if len(data) < 8:
        raise ValueError(f"帧过短: {len(data)} 字节")
    header_size_bytes = (data[0] & 0x0F) * 4
    msg_type = (data[1] >> 4) & 0xF
    flags = data[1] & 0xF
    compression = data[2] & 0xF
    pos = header_size_bytes

    if msg_type == MSG_TYPE_ERROR:
        (error_code,) = struct.unpack(">I", data[pos : pos + 4])
        (msg_size,) = struct.unpack(">I", data[pos + 4 : pos + 8])
        raw = data[pos + 8 : pos + 8 + msg_size]
        if compression == COMPRESS_GZIP:
            try:
                raw = gzip.decompress(raw)
            except OSError:
                pass  # 个别实现错误帧消息不压缩
        return ServerFrame(
            kind="error",
            error_code=error_code,
            error_message=raw.decode("utf-8", errors="replace"),
        )

    sequence: Optional[int] = None
    if flags in (FLAG_POS_SEQ, FLAG_NEG_SEQ):
        (sequence,) = struct.unpack(">i", data[pos : pos + 4])
        pos += 4
    is_last = flags in (FLAG_LAST_NO_SEQ, FLAG_NEG_SEQ) or (
        sequence is not None and sequence < 0
    )
    (payload_size,) = struct.unpack(">I", data[pos : pos + 4])
    pos += 4
    raw = data[pos : pos + payload_size]
    if compression == COMPRESS_GZIP:
        raw = gzip.decompress(raw)
    payload: Dict[str, Any] = {}
    if raw:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"_raw": raw.decode("utf-8", errors="replace")}

    if msg_type == MSG_TYPE_FULL_SERVER:
        return ServerFrame(kind="result", sequence=sequence, is_last=is_last, payload=payload)
    return ServerFrame(kind="other", sequence=sequence, is_last=is_last, payload=payload)

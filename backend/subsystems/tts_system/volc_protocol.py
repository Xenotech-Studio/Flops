"""火山引擎 豆包语音合成大模型 · 双向流式 TTS 的 WebSocket 二进制帧协议。

与 ASR(sauc)同宗但布局不同:TTS 双向流式用「事件(event)」驱动,不用 sequence。

帧布局(所有整数大端 signed int32):
    [4B header] [4B event] [可选 4B session_id_size + session_id] [4B payload_size] [payload]

header:
    byte0 = (protocol_version=0b0001 << 4) | (header_size=0b0001)   # header_size 单位 ×4 字节
    byte1 = (message_type << 4) | flags                            # flags 含 WITH_EVENT 位
    byte2 = (serialization << 4) | compression
    byte3 = 0x00 保留

客户端固定 flags=WITH_EVENT、serialization=JSON、compression=NONE(payload 不压缩)。
事件流:StartConnection→(ConnectionStarted)→StartSession→(SessionStarted)→
        TaskRequest*(发文本)→FinishSession→ 音频帧(TTSResponse)* →SessionFinished。

服务端回包里 message_type=AUDIO_ONLY 且 event=TTSResponse 的 payload 即原始音频字节
(本模块请求 pcm/raw,故 payload 是 s16le PCM);FULL_SERVER 帧携带 JSON 元信息或分句边界。

协议来源:火山官方文档(volcengine.com/docs/6561/1739228 双向流式)及官方/社区 Python demo
(xiaozhi-esp32-server huoshan_double_stream),字节布局交叉核对。
"""
from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, Optional


def _empty_dict() -> Dict[str, Any]:
    return {}

PROTOCOL_VERSION = 0b0001
HEADER_SIZE_UNITS = 0b0001  # 1 × 4 字节

MSG_TYPE_FULL_CLIENT = 0b0001   # 客户端→服务端
MSG_TYPE_AUDIO_ONLY = 0b1011    # 服务端→客户端:音频负载
MSG_TYPE_FULL_SERVER = 0b1001   # 服务端→客户端:JSON 元信息 / 分句边界
MSG_TYPE_ERROR = 0b1111         # 服务端→客户端:错误

FLAG_NONE = 0b0000
FLAG_WITH_EVENT = 0b0100        # optional 区携带 event(int32)

SERIAL_NONE = 0b0000
SERIAL_JSON = 0b0001

COMPRESS_NONE = 0b0000
COMPRESS_GZIP = 0b0001

# ── 事件号(event)────────────────────────────────────────────────────────────
EVENT_NONE = 0
# 上行连接级
EVENT_START_CONNECTION = 1
EVENT_FINISH_CONNECTION = 2
# 下行连接级
EVENT_CONNECTION_STARTED = 50
EVENT_CONNECTION_FAILED = 51
EVENT_CONNECTION_FINISHED = 52
# 上行会话级
EVENT_START_SESSION = 100
EVENT_CANCEL_SESSION = 101
EVENT_FINISH_SESSION = 102
# 下行会话级
EVENT_SESSION_STARTED = 150
EVENT_SESSION_CANCELED = 151
EVENT_SESSION_FINISHED = 152
EVENT_SESSION_FAILED = 153
# 上行任务
EVENT_TASK_REQUEST = 200
# 下行 TTS
EVENT_TTS_SENTENCE_START = 350
EVENT_TTS_SENTENCE_END = 351
EVENT_TTS_RESPONSE = 352
EVENT_TTS_SUBTITLE = 364


def _client_header() -> bytes:
    return bytes(
        [
            (PROTOCOL_VERSION << 4) | HEADER_SIZE_UNITS,
            (MSG_TYPE_FULL_CLIENT << 4) | FLAG_WITH_EVENT,
            (SERIAL_JSON << 4) | COMPRESS_NONE,
            0x00,
        ]
    )


def build_client_event(event: int, payload: Dict[str, Any], *, session_id: Optional[str] = None) -> bytes:
    """打包一条上行事件帧。payload 为 JSON dict(不压缩);会话级事件带 session_id。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    buf = bytearray(_client_header())
    buf += struct.pack(">i", event)
    if session_id is not None:
        sid = session_id.encode("utf-8")
        buf += struct.pack(">i", len(sid))
        buf += sid
    buf += struct.pack(">i", len(body))
    buf += body
    return bytes(buf)


@dataclass
class ServerFrame:
    """解析后的服务端帧。

    kind:
        "audio"             TTSResponse,audio 为原始音频字节
        "sentence_start"    一句合成开始(payload 含 {"text": ...})
        "sentence_end"      一句合成结束
        "session_started"   会话就绪
        "session_finished"  会话结束(音频已发完)
        "connection_started"/"connection_finished"  连接级
        "error"             错误(error_code/error_message)
        "other"             其它/忽略
    """

    kind: str
    event: int = EVENT_NONE
    session_id: str = ""
    audio: bytes = b""
    payload: Dict[str, Any] = field(default_factory=_empty_dict)
    meta: str = ""
    error_code: Optional[int] = None
    error_message: str = ""


def _read_sized(data: bytes, pos: int) -> tuple[bytes, int]:
    """读 [int32 size][bytes],返回 (bytes, 新 pos)。越界则返回空。"""
    if pos + 4 > len(data):
        return b"", len(data)
    (size,) = struct.unpack(">i", data[pos : pos + 4])
    pos += 4
    if size < 0:
        size = 0
    chunk = data[pos : pos + size]
    return chunk, pos + size


def parse_server_frame(data: bytes) -> ServerFrame:
    """解析服务端帧(audio-only / full-server / error)。"""
    if len(data) < 4:
        raise ValueError(f"帧过短: {len(data)} 字节")
    header_size_bytes = (data[0] & 0x0F) * 4
    msg_type = (data[1] >> 4) & 0xF
    flags = data[1] & 0xF
    pos = header_size_bytes

    if msg_type == MSG_TYPE_ERROR:
        error_code = None
        if pos + 4 <= len(data):
            (error_code,) = struct.unpack(">i", data[pos : pos + 4])
            pos += 4
        raw, pos = _read_sized(data, pos)
        return ServerFrame(
            kind="error",
            error_code=error_code,
            error_message=raw.decode("utf-8", errors="replace"),
        )

    event = EVENT_NONE
    if flags & FLAG_WITH_EVENT and pos + 4 <= len(data):
        (event,) = struct.unpack(">i", data[pos : pos + 4])
        pos += 4

    if event == EVENT_NONE:
        return ServerFrame(kind="other", event=event)

    if event == EVENT_CONNECTION_STARTED:
        conn_id, pos = _read_sized(data, pos)
        return ServerFrame(kind="connection_started", event=event, meta=conn_id.decode("utf-8", "replace"))
    if event == EVENT_CONNECTION_FINISHED:
        return ServerFrame(kind="connection_finished", event=event)
    if event == EVENT_CONNECTION_FAILED:
        meta, pos = _read_sized(data, pos)
        text = meta.decode("utf-8", "replace")
        return ServerFrame(kind="error", event=event, meta=text, error_message=text or "connection failed")

    # 以下均为会话级:先读 session_id
    sid_bytes, pos = _read_sized(data, pos)
    session_id = sid_bytes.decode("utf-8", "replace")

    if event in (EVENT_SESSION_STARTED, EVENT_SESSION_FINISHED, EVENT_SESSION_CANCELED):
        meta, pos = _read_sized(data, pos)
        kind = "session_started" if event == EVENT_SESSION_STARTED else (
            "session_finished" if event == EVENT_SESSION_FINISHED else "other"
        )
        return ServerFrame(kind=kind, event=event, session_id=session_id, meta=meta.decode("utf-8", "replace"))
    if event == EVENT_SESSION_FAILED:
        meta, pos = _read_sized(data, pos)
        text = meta.decode("utf-8", "replace")
        return ServerFrame(kind="error", event=event, session_id=session_id, meta=text, error_message=text or "session failed")

    # TTSResponse(音频)/ TTSSentenceStart / TTSSentenceEnd:session_id 后跟一段 payload
    body, pos = _read_sized(data, pos)
    if event == EVENT_TTS_RESPONSE and msg_type == MSG_TYPE_AUDIO_ONLY:
        return ServerFrame(kind="audio", event=event, session_id=session_id, audio=body)

    payload: Dict[str, Any] = {}
    if body:
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = {"_raw": body.decode("utf-8", errors="replace")}
    if event == EVENT_TTS_SENTENCE_START:
        return ServerFrame(kind="sentence_start", event=event, session_id=session_id, payload=payload)
    if event == EVENT_TTS_SENTENCE_END:
        return ServerFrame(kind="sentence_end", event=event, session_id=session_id, payload=payload)
    if event == EVENT_TTS_SUBTITLE:
        return ServerFrame(kind="subtitle", event=event, session_id=session_id, payload=payload)
    return ServerFrame(kind="other", event=event, session_id=session_id, payload=payload)

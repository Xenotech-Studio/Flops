"""火山 sauc 二进制帧协议离线单测(不联网)。

用法: python tests/test_volc_asr_protocol.py
"""
import gzip
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from subsystems.asr_system import volc_protocol as proto


def _unpack_client_frame(data: bytes):
    """按协议手解客户端帧,验证 pack 输出的字节布局。"""
    assert data[0] == (1 << 4) | 1, "version/header_size"
    msg_type = (data[1] >> 4) & 0xF
    flags = data[1] & 0xF
    serialization = (data[2] >> 4) & 0xF
    compression = data[2] & 0xF
    assert data[3] == 0
    pos = 4
    sequence = None
    if flags in (proto.FLAG_POS_SEQ, proto.FLAG_NEG_SEQ):
        (sequence,) = struct.unpack(">i", data[pos : pos + 4])
        pos += 4
    (size,) = struct.unpack(">I", data[pos : pos + 4])
    pos += 4
    payload = data[pos : pos + size]
    assert pos + size == len(data), "payload size 必须是压缩后长度且帧无多余字节"
    if compression == proto.COMPRESS_GZIP:
        payload = gzip.decompress(payload)
    return msg_type, flags, serialization, sequence, payload


def test_full_client_request():
    cfg = {"audio": {"format": "pcm", "rate": 16000}, "request": {"model_name": "bigmodel"}}
    frame = proto.build_full_client_request(cfg, sequence=1)
    msg_type, flags, serialization, seq, payload = _unpack_client_frame(frame)
    assert msg_type == proto.MSG_TYPE_FULL_CLIENT
    assert flags == proto.FLAG_POS_SEQ and seq == 1
    assert serialization == proto.SERIAL_JSON
    assert json.loads(payload) == cfg
    print("✓ full client request")


def test_audio_frames():
    pcm = bytes(range(256)) * 25  # 6400 字节,一片 200ms
    frame = proto.build_audio_frame(pcm, sequence=2)
    msg_type, flags, _, seq, payload = _unpack_client_frame(frame)
    assert msg_type == proto.MSG_TYPE_AUDIO_ONLY
    assert flags == proto.FLAG_POS_SEQ and seq == 2
    assert payload == pcm

    last = proto.build_audio_frame(b"", sequence=7, is_last=True)
    _, flags, _, seq, payload = _unpack_client_frame(last)
    assert flags == proto.FLAG_NEG_SEQ and seq == -7, "最后一包 sequence 必须为负"
    assert payload == b""
    print("✓ audio frames(含负 sequence 尾包)")


def test_parse_server_result():
    body = {
        "audio_info": {"duration": 1200},
        "result": {
            "text": "你好 world",
            "utterances": [{"text": "你好 world", "definite": False, "start_time": 0, "end_time": 1200}],
        },
    }
    payload = gzip.compress(json.dumps(body).encode())
    frame = bytes(
        [
            (1 << 4) | 1,
            (proto.MSG_TYPE_FULL_SERVER << 4) | proto.FLAG_POS_SEQ,
            (proto.SERIAL_JSON << 4) | proto.COMPRESS_GZIP,
            0,
        ]
    ) + struct.pack(">i", 3) + struct.pack(">I", len(payload)) + payload
    parsed = proto.parse_server_frame(frame)
    assert parsed.kind == "result" and not parsed.is_last and parsed.sequence == 3
    assert parsed.result["text"] == "你好 world"
    assert parsed.result["utterances"][0]["definite"] is False

    # 末包:负 sequence + FLAG_NEG_SEQ
    frame_last = bytes(
        [
            (1 << 4) | 1,
            (proto.MSG_TYPE_FULL_SERVER << 4) | proto.FLAG_NEG_SEQ,
            (proto.SERIAL_JSON << 4) | proto.COMPRESS_GZIP,
            0,
        ]
    ) + struct.pack(">i", -9) + struct.pack(">I", len(payload)) + payload
    parsed = proto.parse_server_frame(frame_last)
    assert parsed.is_last and parsed.sequence == -9
    print("✓ server result 帧解析(含末包)")


def test_parse_server_error():
    msg = "invalid request".encode()
    frame = bytes(
        [
            (1 << 4) | 1,
            (proto.MSG_TYPE_ERROR << 4) | 0,
            (proto.SERIAL_NONE << 4) | proto.COMPRESS_NONE,
            0,
        ]
    ) + struct.pack(">I", 45000001) + struct.pack(">I", len(msg)) + msg
    parsed = proto.parse_server_frame(frame)
    assert parsed.kind == "error"
    assert parsed.error_code == 45000001
    assert parsed.error_message == "invalid request"
    print("✓ server error 帧解析")


if __name__ == "__main__":
    test_full_client_request()
    test_audio_frames()
    test_parse_server_result()
    test_parse_server_error()
    print("全部通过")

"""Tests for Markdown TTS alignment, Doubao TTS 2.0 subtitle parsing, on-demand synthesis, and encryption isolation."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
from typing import Any, Dict, List, Optional, Tuple

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from flops_agent.crypto import aes_gcm_decrypt, aes_gcm_encrypt
from subsystems.auth_system.current_user import get_current_user_id
from subsystems.tts_system import api as tts_api
from subsystems.tts_system import audio_broker, audio_persist, on_demand
from subsystems.tts_system import volc_client, volc_protocol as proto
from subsystems.tts_system.text_alignment import (
    SessionAlignmentTracker,
    extract_speakable_segments,
    extract_turn_speakable_segments,
    is_speakable_text,
)
from subsystems.tts_system.voices import V2_RESOURCE_ID, VOICE_A_SPEAKER_ID
from subsystems.tts_system.volc_client import TTSEvent, VolcTTSSettings


def _utf16_slice(s: str, u16_start: int, u16_end: int) -> str:
    raw = s.encode("utf-16-le")
    return raw[u16_start * 2 : u16_end * 2].decode("utf-16-le")


# ── 1. Markdown normalizer & UTF-16 offset preservation ──────────────────────

def test_extract_speakable_segments_skips_code_tables_and_preserves_utf16_spans() -> None:
    md = (
        "# 标题总结\n\n"
        "请看😀 **重要结论** 和 [设计文档](https://example.com/doc) 的说明。\n\n"
        "```python\n"
        "def secret_code():\n"
        "    return 42\n"
        "```\n\n"
        "| col1 | col2 |\n"
        "| --- | --- |\n"
        "| a | b |\n\n"
        "- 第一条列表项。\n"
        "- 第二条列表项。\n"
    )
    segs = extract_speakable_segments(md, block_idx=0)
    spoken_all = " ".join(s.spoken_text for s in segs)
    assert "标题总结" in spoken_all
    assert "重要结论" in spoken_all
    assert "设计文档" in spoken_all
    assert "第一条列表项" in spoken_all
    assert "第二条列表项" in spoken_all
    assert "secret_code" not in spoken_all
    assert "https://example.com" not in spoken_all
    assert "col1" not in spoken_all

    # Every segment's UTF-16 raw span slices back into the original Markdown cleanly (including emoji surrogate pair).
    for seg in segs:
        raw_piece = _utf16_slice(md, seg.raw_start, seg.raw_end)
        assert raw_piece.strip()
    emoji_seg = next(s for s in segs if "重要结论" in s.spoken_text)
    assert "重要结论" in _utf16_slice(md, emoji_seg.raw_start, emoji_seg.raw_end)


def test_is_speakable_text_and_multi_block_turn() -> None:
    assert is_speakable_text("```js\nconsole.log(1)\n```") is False
    assert is_speakable_text("https://example.com/only-link") is False
    assert is_speakable_text("第一段正文。") is True

    segs = extract_turn_speakable_segments(["先查一下文件。", "这是工具执行后的最终结论。"])
    assert [s.block_idx for s in segs] == [0, 1]


# ── 2. Doubao TTS 2.0 protocol event=364 TTSSubtitle parsing ─────────────────

def _build_server_event_frame(event: int, session_id: str, payload: Dict[str, Any]) -> bytes:
    header = bytes([
        (proto.PROTOCOL_VERSION << 4) | proto.HEADER_SIZE_UNITS,
        (proto.MSG_TYPE_FULL_SERVER << 4) | proto.FLAG_WITH_EVENT,
        (proto.SERIAL_JSON << 4) | proto.COMPRESS_NONE,
        0x00,
    ])
    sid = session_id.encode("utf-8")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return (
        header
        + struct.pack(">i", event)
        + struct.pack(">i", len(sid))
        + sid
        + struct.pack(">i", len(body))
        + body
    )


def test_volc_protocol_parses_event_364_subtitle() -> None:
    payload = {
        "text": "你好世界。",
        "words": [
            {"word": "你", "startTime": 0.0, "endTime": 0.12},
            {"word": "好", "startTime": 0.12, "endTime": 0.25},
            {"word": "世界。", "startTime": 0.25, "endTime": 0.68},
        ],
    }
    raw = _build_server_event_frame(proto.EVENT_TTS_SUBTITLE, "sess-1", payload)
    frame = proto.parse_server_frame(raw)
    assert frame.kind == "subtitle"
    assert frame.event == proto.EVENT_TTS_SUBTITLE
    assert frame.payload["text"] == "你好世界。"
    assert len(frame.payload["words"]) == 3


# ── 3. SessionAlignmentTracker precision & degradation ───────────────────────

def test_tracker_subtitle_and_fallback_degradation() -> None:
    segs = extract_speakable_segments("第一句测试。第二句继续。", block_idx=0)
    assert len(segs) == 2

    # Case A: Doubao TTS 2.0 subtitle (event=364) arrives after sentence_end
    t_sub = SessionAlignmentTracker(seg_idx=0, sample_rate=24000)
    for s in segs:
        t_sub.record_fed(s)
    t_sub.on_sentence_start()
    t_sub.on_audio_bytes(24000 * 2 * 2)  # 2000ms PCM
    t_sub.on_sentence_end("第一句测试。第二句继续。")
    live1 = t_sub.on_subtitle("第一句测试。", {"words": [{"word": "第", "startTime": 0.0, "endTime": 0.2}, {"word": "试。", "startTime": 0.5, "endTime": 0.8}]})
    live2 = t_sub.on_subtitle("第二句继续。", {"words": [{"word": "第", "startTime": 1.1, "endTime": 1.3}, {"word": "续。", "startTime": 1.6, "endTime": 1.9}]})
    assert len(live1) == 1 and live1[0].start_ms == 0 and live1[0].end_ms == 800
    assert len(live2) == 1 and live2[0].start_ms == 1100 and live2[0].end_ms == 1900
    units, prec = t_sub.finalize()
    assert prec == "subtitle"
    assert len(units) == 2
    assert units[0].end_ms == 800
    assert units[1].start_ms == 1100

    # Case B: No event=364 (unsupported language / disabled subtitle) -> sentence_pcm fallback
    t_pcm = SessionAlignmentTracker(seg_idx=0, sample_rate=24000)
    for s in segs:
        t_pcm.record_fed(s)
    t_pcm.on_sentence_start()
    t_pcm.on_audio_bytes(24000 * 2 * 2)
    t_pcm.on_sentence_end("第一句测试。第二句继续。")
    units_pcm, prec_pcm = t_pcm.finalize()
    assert prec_pcm == "sentence_pcm"
    assert len(units_pcm) == 2
    assert units_pcm[0].start_ms == 0
    assert units_pcm[-1].end_ms == 2000

    # Case C: No sentence events at all (aborted mid-stream) -> burst_approx fallback
    t_approx = SessionAlignmentTracker(seg_idx=0, sample_rate=24000)
    for s in segs:
        t_approx.record_fed(s)
    t_approx.on_audio_bytes(24000 * 2 * 1)  # 1000ms
    units_approx, prec_approx = t_approx.finalize()
    assert prec_approx == "burst_approx"
    assert len(units_approx) == 2


# ── 4. On-demand endpoints: cache hit, single-flight, encryption, isolation ──

class _FakeVolcSession:
    created_count = 0

    def __init__(self, settings: VolcTTSSettings, *, uid: str = "", connect_timeout: float = 10.0) -> None:
        _FakeVolcSession.created_count += 1
        self.settings = settings
        self.uid = uid
        self.texts: List[str] = []

    async def connect(self) -> None:
        await asyncio.sleep(0.01)

    async def send_text(self, text: str) -> None:
        self.texts.append(text)

    async def finish(self) -> None:
        pass

    async def events(self):
        joined = "".join(self.texts)
        yield TTSEvent(kind="sentence_start", text="")
        # 1.2s of silent PCM (24000 * 2 * 1.2 = 57600 bytes)
        yield TTSEvent(kind="audio", audio=b"\x00\x00" * 28800)
        yield TTSEvent(kind="sentence_end", text=joined)
        if self.settings.enable_subtitle:
            yield TTSEvent(
                kind="subtitle",
                text=joined,
                payload={"words": [{"word": joined[:2], "startTime": 0.0, "endTime": 1.1}]},
            )
        yield TTSEvent(kind="done", is_last=True)

    async def close(self) -> None:
        pass


def test_on_demand_cache_hit_singleflight_encrypted_and_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeVolcSession.created_count = 0
    k_conv = os.urandom(32)
    uploaded_blobs: Dict[str, bytes] = {}
    conv_store: Dict[str, Dict[str, Any]] = {
        "conv-plain": {"id": "conv-plain", "user_id": "u-test-1", "encrypted": False},
        "conv-enc": {"id": "conv-enc", "user_id": "u-test-1", "encrypted": True},
        "conv-legacy": {"id": "conv-legacy", "user_id": "u-test-1", "encrypted": False},
        "conv-other": {"id": "conv-other", "user_id": "u-test-2", "encrypted": False},
    }
    msg_store: Dict[Tuple[str, str], List[Dict[str, Any]]] = {
        ("conv-plain", "m-1"): [
            {"_msg_id": "m-1", "run_id": "r-1", "role": "assistant", "content": "第一段说明。第二段结论。", "metadata": {}},
        ],
        ("conv-enc", "m-enc-1"): [
            {
                "_msg_id": "m-enc-1",
                "run_id": "r-enc-1",
                "role": "assistant",
                "content": "",
                "content_ciphertext": base64.b64encode(aes_gcm_encrypt("加密回复正文。".encode("utf-8"), k_conv)).decode("ascii"),
                "metadata": {},
            },
        ],
        ("conv-legacy", "m-old"): [
            {
                "_msg_id": "m-old",
                "run_id": "r-old",
                "role": "assistant",
                "content": "老缓存消息。",
                "metadata": {
                    "audio": {
                        "format": "mp3",
                        "sample_rate": 24000,
                        "segments": ["https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/u-test-1/tts/legacy.mp3"],
                        "encrypted": False,
                    }
                },
            }
        ],
    }

    def fake_get_conv(cid: str) -> Optional[Dict[str, Any]]:
        return conv_store.get(cid)

    def fake_get_turn(cid: str, *, msg_id: Optional[str] = None, run_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if msg_id and (cid, msg_id) in msg_store:
            return msg_store[(cid, msg_id)]
        for (c, _m), msgs in msg_store.items():
            if c == cid and any(m.get("run_id") == run_id for m in msgs):
                return msgs
        return []

    def fake_decrypt(msg: Dict[str, Any], key: bytes) -> Dict[str, Any]:
        ct = msg.get("content_ciphertext")
        if ct:
            plain = aes_gcm_decrypt(base64.b64decode(ct), key).decode("utf-8")
            return {**msg, "content": plain}
        return msg

    def fake_attach_by_id(cid: str, mid: str, audio_meta: Dict[str, Any]) -> bool:
        msgs = msg_store.get((cid, mid))
        if not msgs:
            return False
        msgs[-1]["metadata"]["audio"] = audio_meta
        return True

    def fake_upload(data: bytes, user_id: str, conv_id: str, tag_id: str, *, ext: str, content_type: str) -> str:
        url = f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/{user_id}/tts/{conv_id}_{tag_id}_{len(uploaded_blobs)}.{ext}"
        uploaded_blobs[url] = data
        return url

    monkeypatch.setattr(on_demand, "VolcTTSSession", _FakeVolcSession)
    monkeypatch.setattr(
        on_demand,
        "resolve_user_tts_settings",
        lambda uid: VolcTTSSettings(api_key="test-key", resource_id=V2_RESOURCE_ID, speaker=VOICE_A_SPEAKER_ID),
    )
    monkeypatch.setattr(audio_persist, "encode_pcm_to_mp3", lambda pcm, sr: b"ID3-MOCK-MP3-" + bytes([len(pcm) % 251]))
    monkeypatch.setattr(audio_persist, "_upload_bytes", fake_upload)
    audio_persist.configure(
        get_conversation=fake_get_conv,
        attach_message_audio=lambda cid, rid, meta: fake_attach_by_id(cid, "m-1", meta),
        attach_message_audio_by_msg_id=fake_attach_by_id,
    )
    on_demand.configure(
        get_conversation=fake_get_conv,
        get_assistant_turn_messages=fake_get_turn,
        decrypt_message=fake_decrypt,
        unwrap_k_conv_wire=lambda wire: base64.b64decode(wire),
    )

    app = FastAPI()
    app.include_router(tts_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: "u-test-1"

    with TestClient(app) as client:
        # 1) Legacy v1 cache hit: ZERO Volc calls, returns old segments intact
        r_old = client.post("/api/tts/messages/synthesize", json={"conversation_id": "conv-legacy", "msg_id": "m-old"})
        assert r_old.status_code == 200
        assert r_old.json()["cached"] is True
        assert _FakeVolcSession.created_count == 0

        # 2) Cross-account isolation: User 1 cannot access User 2's conversation
        r_other = client.post("/api/tts/messages/synthesize", json={"conversation_id": "conv-other", "msg_id": "m-x"})
        assert r_other.status_code == 404

        # 3) Plaintext cache miss -> synthesizes once, persists mp3 + align.json -> second call hits cache
        r1 = client.post("/api/tts/messages/synthesize", json={"conversation_id": "conv-plain", "msg_id": "m-1"})
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["cached"] is False
        assert body1["audio"]["has_alignment"] is True
        assert body1["audio"]["alignment_url"].endswith(".align.json")
        assert body1["audio"]["precision"] == "subtitle"
        assert _FakeVolcSession.created_count == 1

        r2 = client.post("/api/tts/messages/synthesize", json={"conversation_id": "conv-plain", "msg_id": "m-1"})
        assert r2.status_code == 200
        assert r2.json()["cached"] is True
        assert _FakeVolcSession.created_count == 1

        # 4) Encrypted conversation: missing k_conv_wire rejected (400)
        r_enc_no_key = client.post("/api/tts/messages/synthesize", json={"conversation_id": "conv-enc", "msg_id": "m-enc-1"})
        assert r_enc_no_key.status_code == 400

        # 5) Encrypted conversation with k_conv_wire: encrypts .mp3.enc & .align.json.enc, NO plaintext alignment in metadata or response
        wire = base64.b64encode(k_conv).decode("ascii")
        r_enc = client.post(
            "/api/tts/messages/synthesize",
            json={"conversation_id": "conv-enc", "msg_id": "m-enc-1", "k_conv_wire": wire},
        )
        assert r_enc.status_code == 200
        enc_body = r_enc.json()
        assert "alignment" not in enc_body
        assert "alignment_ciphertext_b64" in enc_body
        assert enc_body["audio"]["encrypted"] is True
        assert enc_body["audio"]["segments"][0].endswith(".mp3.enc")
        align_url = enc_body["audio"]["alignment_url"]
        assert align_url.endswith(".align.json.enc")
        # Stored COS alignment blob is ciphertext (not readable JSON) and decrypts with k_conv
        raw_cos_align = uploaded_blobs[align_url]
        with pytest.raises(Exception):
            json.loads(raw_cos_align.decode("utf-8"))
        decrypted_align = json.loads(aes_gcm_decrypt(raw_cos_align, k_conv).decode("utf-8"))
        assert decrypted_align["precision"] == "subtitle"
        assert len(decrypted_align["units"]) == 1

        # 6) Selection-only synthesis: ephemeral MP3 + alignment, does NOT upload to COS
        blobs_before = len(uploaded_blobs)
        r_sel = client.post(
            "/api/tts/selection/synthesize",
            json={"conversation_id": "conv-plain", "text": "只朗读这一小段。"},
        )
        assert r_sel.status_code == 200
        sel_body = r_sel.json()
        assert base64.b64decode(sel_body["audio_b64"]).startswith(b"ID3-MOCK-MP3-")
        assert len(uploaded_blobs) == blobs_before  # zero COS writes

        # 7) Blob proxy path isolation & SSRF guard
        r_ssrf = client.get("/api/tts/blob", params={"url": "https://evil.example.com/CHAT_FILES/u-test-1/tts/a.mp3"})
        assert r_ssrf.status_code == 403
        r_cross = client.get(
            "/api/tts/blob",
            params={"url": "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/u-test-2/tts/a.mp3"},
        )
        assert r_cross.status_code == 403


def test_single_flight_deduplicates_concurrent_message_synthesis(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeVolcSession.created_count = 0
    msg_meta: Dict[str, Any] = {}
    conv = {"id": "conv-sf", "user_id": "u-sf", "encrypted": False}
    msg = {"_msg_id": "m-sf", "run_id": "r-sf", "role": "assistant", "content": "并发去重测试。", "metadata": msg_meta}

    monkeypatch.setattr(on_demand, "VolcTTSSession", _FakeVolcSession)
    monkeypatch.setattr(
        on_demand,
        "resolve_user_tts_settings",
        lambda uid: VolcTTSSettings(api_key="test-key", resource_id=V2_RESOURCE_ID, speaker=VOICE_A_SPEAKER_ID),
    )
    monkeypatch.setattr(audio_persist, "encode_pcm_to_mp3", lambda pcm, sr: b"ID3-SF")
    monkeypatch.setattr(
        audio_persist,
        "_upload_bytes",
        lambda data, user_id, conv_id, tag_id, *, ext, content_type: f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/{user_id}/tts/{tag_id}.{ext}",
    )
    audio_persist.configure(
        get_conversation=lambda cid: conv if cid == "conv-sf" else None,
        attach_message_audio=lambda cid, rid, meta: (msg_meta.update({"audio": meta}) or True),
        attach_message_audio_by_msg_id=lambda cid, mid, meta: (msg_meta.update({"audio": meta}) or True),
    )
    on_demand.configure(
        get_conversation=lambda cid: conv if cid == "conv-sf" else None,
        get_assistant_turn_messages=lambda cid, **kw: [msg] if cid == "conv-sf" else [],
        decrypt_message=lambda m, k: m,
    )

    async def _go() -> List[Dict[str, Any]]:
        return await asyncio.gather(
            on_demand.synthesize_message_audio("u-sf", conversation_id="conv-sf", msg_id="m-sf"),
            on_demand.synthesize_message_audio("u-sf", conversation_id="conv-sf", msg_id="m-sf"),
            on_demand.synthesize_message_audio("u-sf", conversation_id="conv-sf", msg_id="m-sf"),
        )

    results = asyncio.run(_go())
    assert len(results) == 3
    assert _FakeVolcSession.created_count == 1
    assert all(r["audio"]["segments"][0].endswith(".mp3") for r in results)

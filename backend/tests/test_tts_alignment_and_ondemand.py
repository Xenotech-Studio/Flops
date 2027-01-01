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


# ── 5. Streaming on-demand synthesis, final-block scoping, cancel & recovery ─

def _parse_binary_frames(raw: bytes) -> List[Tuple[str, Any]]:
    frames: List[Tuple[str, Any]] = []
    pos = 0
    while pos + 5 <= len(raw):
        ftype, flen = struct.unpack(">BI", raw[pos : pos + 5])
        pos += 5
        payload = raw[pos : pos + flen]
        pos += flen
        if ftype == on_demand.FRAME_JSON:
            frames.append(("json", json.loads(payload.decode("utf-8"))))
        elif ftype == on_demand.FRAME_PCM:
            frames.append(("pcm", payload))
        else:
            raise AssertionError(f"Unknown frame type {ftype}")
    assert pos == len(raw)
    return frames


def test_streaming_message_first_chunk_before_finish_and_final_block_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proves:
    1) First PCM frame arrives BEFORE synthesis finishes and BEFORE MP3/COS persist.
    2) Multi-block turn (separated by tool calls + in-run injection) synthesizes ONLY
       the final assistant text block (all its paragraphs), NEVER earlier pre-tool text.
    3) Background persistence attaches `scope=final_block` cache so next call is a 0-TTS cache hit.
    """
    fed_history: List[List[str]] = []
    persist_started = False
    first_pcm_seen_before_second_chunk = False
    second_chunk_gate = asyncio.Event()
    persist_gate = asyncio.Event()
    uploaded_blobs: Dict[str, bytes] = {}
    conv = {"id": "conv-multi", "user_id": "u-stream", "encrypted": False}
    turn_msgs: List[Dict[str, Any]] = [
        {"_msg_id": "m-1", "run_id": "r-multi", "role": "assistant", "content": "先查一下日志，请稍等。", "metadata": {}},
        {
            "_msg_id": "m-2",
            "run_id": "r-multi",
            "role": "assistant",
            "content": "这是最终回复第一段。\n\n这是最终回复第二段结论。",
            "metadata": {},
        },
    ]

    class _PacedVolcSession:
        def __init__(self, settings: VolcTTSSettings, *, uid: str = "", connect_timeout: float = 10.0) -> None:
            self.settings = settings
            self.texts: List[str] = []

        async def connect(self) -> None:
            pass

        async def send_text(self, text: str) -> None:
            self.texts.append(text)

        async def finish(self) -> None:
            fed_history.append(list(self.texts))

        async def events(self):
            yield TTSEvent(kind="sentence_start", text="")
            yield TTSEvent(kind="audio", audio=b"\x01\x00" * 4800)  # 200ms PCM chunk 1
            await second_chunk_gate.wait()
            yield TTSEvent(kind="audio", audio=b"\x02\x00" * 4800)  # 200ms PCM chunk 2
            joined = "".join(self.texts)
            yield TTSEvent(kind="sentence_end", text=joined)
            yield TTSEvent(
                kind="subtitle",
                text="这是最终回复第一段。",
                payload={"words": [{"word": "这", "startTime": 0.0, "endTime": 0.18}]},
            )
            yield TTSEvent(
                kind="subtitle",
                text="这是最终回复第二段结论。",
                payload={"words": [{"word": "这", "startTime": 0.2, "endTime": 0.39}]},
            )
            yield TTSEvent(kind="done", is_last=True)

        async def close(self) -> None:
            pass

    async def fake_persist_burst_audio(
        user_id: str,
        conv_id: str,
        run_id: str,
        pcm: bytes,
        sample_rate: int,
        segments_so_far: List[str],
        k_conv: Optional[bytes] = None,
        *,
        alignment_manifest: Optional[Dict[str, Any]] = None,
        durations_ms: Optional[List[int]] = None,
        speaker: str = "",
        speech_rate: int = 0,
        msg_id: Optional[str] = None,
        scope: Optional[str] = None,
        target_block_idx: Optional[int] = None,
        block_count: Optional[int] = None,
        target_text_tag: Optional[str] = None,
        attach_to_message: bool = True,
    ) -> Dict[str, Any]:
        nonlocal persist_started
        persist_started = True
        await persist_gate.wait()
        url = f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/{user_id}/tts/{conv_id}_final.mp3"
        align_url = f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/{user_id}/tts/{conv_id}_final.align.json"
        uploaded_blobs[url] = b"ID3-FINAL"
        if alignment_manifest:
            uploaded_blobs[align_url] = json.dumps(alignment_manifest, ensure_ascii=False).encode("utf-8")
        meta: Dict[str, Any] = {
            "version": 2,
            "format": "mp3",
            "sample_rate": sample_rate,
            "segments": list(segments_so_far) + [url],
            "encrypted": False,
            "durations_ms": list(durations_ms or [400]),
            "has_alignment": True,
            "alignment_url": align_url,
            "precision": "subtitle",
            "scope": scope,
            "target_block_idx": target_block_idx,
            "block_count": block_count,
            "target_text_tag": target_text_tag,
        }
        if attach_to_message:
            turn_msgs[-1]["metadata"]["audio"] = meta
        return meta

    monkeypatch.setattr(on_demand, "VolcTTSSession", _PacedVolcSession)
    monkeypatch.setattr(
        on_demand,
        "resolve_user_tts_settings",
        lambda uid: VolcTTSSettings(api_key="test-key", resource_id=V2_RESOURCE_ID, speaker=VOICE_A_SPEAKER_ID),
    )
    monkeypatch.setattr(audio_persist, "persist_burst_audio", fake_persist_burst_audio)
    on_demand.configure(
        get_conversation=lambda cid: conv if cid == "conv-multi" else None,
        get_assistant_turn_messages=lambda cid, **kw: turn_msgs if cid == "conv-multi" else [],
        decrypt_message=lambda m, k: m,
    )

    async def _run() -> None:
        nonlocal first_pcm_seen_before_second_chunk
        stream = await on_demand.prepare_message_audio_stream(
            "u-stream", conversation_id="conv-multi", msg_id="m-2",
        )
        seen: List[Tuple[str, Any]] = []
        stream_end_before_persist = False
        async for chunk in stream:
            parsed = _parse_binary_frames(chunk)
            seen.extend(parsed)
            for kind, payload in parsed:
                if kind == "pcm" and not second_chunk_gate.is_set():
                    first_pcm_seen_before_second_chunk = True
                    assert persist_started is False  # First PCM arrived BEFORE persistence!
                    second_chunk_gate.set()
                elif kind == "json" and payload.get("type") == "stream_end":
                    stream_end_before_persist = not persist_gate.is_set()
                    persist_gate.set()

        assert first_pcm_seen_before_second_chunk is True
        assert stream_end_before_persist is True
        # ONLY final block's paragraphs were fed to Volcengine (NOT "先查一下日志")!
        assert len(fed_history) == 1
        fed_joined = "".join(fed_history[0])
        assert "先查一下日志" not in fed_joined
        assert "这是最终回复第一段" in fed_joined
        assert "这是最终回复第二段结论" in fed_joined

        # Check saved audio metadata & alignment block_idx == 1
        saved_frames = [p for k, p in seen if k == "json" and p.get("type") == "audio_saved"]
        assert len(saved_frames) == 1
        saved_audio = saved_frames[0]["audio"]
        assert saved_audio["scope"] == "final_block"
        assert saved_audio["target_block_idx"] == 1
        assert saved_audio["block_count"] == 2
        assert saved_audio["target_text_tag"].startswith("sha256:")
        assert all(u["block_idx"] == 1 for u in saved_frames[0]["alignment"]["units"])

        # Second request hits cache immediately with ZERO Volcengine calls!
        stream2 = await on_demand.prepare_message_audio_stream(
            "u-stream", conversation_id="conv-multi", msg_id="m-2",
        )
        raw2 = b"".join([c async for c in stream2])
        frames2 = _parse_binary_frames(raw2)
        assert frames2[0][0] == "json" and frames2[0][1]["type"] == "cached"
        assert len(fed_history) == 1

    asyncio.run(_run())


def test_multi_block_legacy_cache_never_misplays_earlier_text_and_empty_tail_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies:
    - Multi-block turn with legacy v1 cache (no alignment_url) does NOT return cached;
      it synthesizes ONLY the final block.
    - Multi-block turn with live v2 aligned cache returns cached (0 synthesis).
    - Turn with empty final assistant msg after tool falls back to last non-empty text block.
    - Turn with non-speakable code-only final block returns 422 instead of reading earlier text.
    """
    fed_texts: List[str] = []

    class _RecordingSession(_FakeVolcSession):
        async def finish(self) -> None:
            fed_texts.append("".join(self.texts))

    conv = {"id": "conv-edge", "user_id": "u-edge", "encrypted": False}
    cases: Dict[str, List[Dict[str, Any]]] = {
        "m-legacy-multi": [
            {"_msg_id": "m-lm-1", "run_id": "r-lm", "role": "assistant", "content": "前文探索过程。", "metadata": {}},
            {
                "_msg_id": "m-legacy-multi",
                "run_id": "r-lm",
                "role": "assistant",
                "content": "真正最终结论。",
                "metadata": {
                    "audio": {
                        "format": "mp3",
                        "sample_rate": 24000,
                        "segments": ["https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/u-edge/tts/old_multi.mp3"],
                        "encrypted": False,
                    }
                },
            },
        ],
        "m-live-multi": [
            {"_msg_id": "m-lv-1", "run_id": "r-lv", "role": "assistant", "content": "第一段。", "metadata": {}},
            {
                "_msg_id": "m-live-multi",
                "run_id": "r-lv",
                "role": "assistant",
                "content": "第二段。",
                "metadata": {
                    "audio": {
                        "version": 2,
                        "format": "mp3",
                        "sample_rate": 24000,
                        "segments": [
                            "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/u-edge/tts/s0.mp3",
                            "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/u-edge/tts/s1.mp3",
                        ],
                        "encrypted": False,
                        "has_alignment": True,
                        "alignment_url": "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/u-edge/tts/live.align.json",
                        "precision": "subtitle",
                    }
                },
            },
        ],
        "m-empty-tail": [
            {"_msg_id": "m-et-1", "run_id": "r-et", "role": "assistant", "content": "已为你打开文档。", "metadata": {}},
            {"_msg_id": "m-empty-tail", "run_id": "r-et", "role": "assistant", "content": "   ", "metadata": {}},
        ],
        "m-code-tail": [
            {"_msg_id": "m-ct-1", "run_id": "r-ct", "role": "assistant", "content": "我先查一下代码。", "metadata": {}},
            {"_msg_id": "m-code-tail", "run_id": "r-ct", "role": "assistant", "content": "```python\nprint(1)\n```", "metadata": {}},
        ],
    }

    monkeypatch.setattr(on_demand, "VolcTTSSession", _RecordingSession)
    monkeypatch.setattr(
        on_demand,
        "resolve_user_tts_settings",
        lambda uid: VolcTTSSettings(api_key="test-key", resource_id=V2_RESOURCE_ID, speaker=VOICE_A_SPEAKER_ID),
    )
    monkeypatch.setattr(audio_persist, "encode_pcm_to_mp3", lambda pcm, sr: b"ID3-EDGE")
    monkeypatch.setattr(
        audio_persist,
        "_upload_bytes",
        lambda data, user_id, conv_id, tag_id, *, ext, content_type: f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/{user_id}/tts/{tag_id}.{ext}",
    )
    audio_persist.configure(
        get_conversation=lambda cid: conv if cid == "conv-edge" else None,
        attach_message_audio=lambda cid, rid, meta: True,
        attach_message_audio_by_msg_id=lambda cid, mid, meta: True,
    )
    on_demand.configure(
        get_conversation=lambda cid: conv if cid == "conv-edge" else None,
        get_assistant_turn_messages=lambda cid, msg_id=None, run_id=None: cases.get(msg_id or "", []),
        decrypt_message=lambda m, k: m,
    )

    async def _run() -> None:
        # 1) Legacy multi-block cache -> NOT cached; synthesizes ONLY "真正最终结论。"
        s1 = await on_demand.prepare_message_audio_stream("u-edge", conversation_id="conv-edge", msg_id="m-legacy-multi")
        f1 = _parse_binary_frames(b"".join([c async for c in s1]))
        assert any(k == "pcm" for k, _ in f1)
        assert fed_texts[-1] == "真正最终结论。"

        # 2) Live-streamed multi-block v2 cache with subtitle alignment -> cached (0 Volc calls)
        count_before = len(fed_texts)
        s2 = await on_demand.prepare_message_audio_stream("u-edge", conversation_id="conv-edge", msg_id="m-live-multi")
        f2 = _parse_binary_frames(b"".join([c async for c in s2]))
        assert f2[0][1]["type"] == "cached"
        assert len(fed_texts) == count_before

        # 3) Empty whitespace final assistant message after tool -> reads last non-empty text block
        s3 = await on_demand.prepare_message_audio_stream("u-edge", conversation_id="conv-edge", msg_id="m-empty-tail")
        _ = b"".join([c async for c in s3])
        assert fed_texts[-1] == "已为你打开文档。"

        # 4) Code-only non-speakable final block -> 422, does NOT leak back to earlier block!
        with pytest.raises(Exception) as exc_info:
            await on_demand.prepare_message_audio_stream("u-edge", conversation_id="conv-edge", msg_id="m-code-tail")
        assert getattr(exc_info.value, "status_code", None) == 422

    asyncio.run(_run())


def test_streaming_cancel_error_empty_audio_encrypted_and_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies cancellation before finish aborts upstream without persisting corrupt cache,
    empty audio / upstream errors recover cleanly, encrypted stream leaks zero plaintext,
    and selection streaming works ephemerally without COS/DB writes."""
    k_conv = os.urandom(32)
    uploaded: List[Tuple[str, bytes]] = []
    attached: List[Dict[str, Any]] = []
    closed_sessions = 0
    mode = {"behavior": "hang_after_first"}

    class _DynamicVolcSession:
        def __init__(self, settings: VolcTTSSettings, *, uid: str = "", connect_timeout: float = 10.0) -> None:
            self.settings = settings
            self.texts: List[str] = []

        async def connect(self) -> None:
            if mode["behavior"] == "upstream_error":
                raise on_demand.VolcTTSError(5001, "mock upstream boom")

        async def send_text(self, text: str) -> None:
            self.texts.append(text)

        async def finish(self) -> None:
            pass

        async def events(self):
            if mode["behavior"] == "empty":
                yield TTSEvent(kind="done", is_last=True)
                return
            yield TTSEvent(kind="sentence_start", text="")
            yield TTSEvent(kind="audio", audio=b"\x03\x00" * 2400)
            if mode["behavior"] == "hang_after_first":
                await asyncio.sleep(30)
            joined = "".join(self.texts)
            yield TTSEvent(kind="sentence_end", text=joined)
            yield TTSEvent(
                kind="subtitle",
                text=joined,
                payload={"words": [{"word": joined[:1], "startTime": 0.0, "endTime": 0.1}]},
            )
            yield TTSEvent(kind="done", is_last=True)

        async def close(self) -> None:
            nonlocal closed_sessions
            closed_sessions += 1

    conv_enc = {"id": "conv-enc-s", "user_id": "u-sec", "encrypted": True}
    msg_enc = {
        "_msg_id": "m-enc-s",
        "run_id": "r-enc-s",
        "role": "assistant",
        "content": "",
        "content_ciphertext": base64.b64encode(aes_gcm_encrypt("绝密加密段落。".encode("utf-8"), k_conv)).decode("ascii"),
        "metadata": {},
    }

    def fake_upload(data: bytes, user_id: str, conv_id: str, tag_id: str, *, ext: str, content_type: str) -> str:
        url = f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/{user_id}/tts/{tag_id}_{len(uploaded)}.{ext}"
        uploaded.append((url, data))
        return url

    monkeypatch.setattr(on_demand, "VolcTTSSession", _DynamicVolcSession)
    monkeypatch.setattr(
        on_demand,
        "resolve_user_tts_settings",
        lambda uid: VolcTTSSettings(api_key="test-key", resource_id=V2_RESOURCE_ID, speaker=VOICE_A_SPEAKER_ID),
    )
    monkeypatch.setattr(audio_persist, "encode_pcm_to_mp3", lambda pcm, sr: b"ID3-SEC")
    monkeypatch.setattr(audio_persist, "_upload_bytes", fake_upload)
    audio_persist.configure(
        get_conversation=lambda cid: conv_enc if cid == "conv-enc-s" else None,
        attach_message_audio=lambda cid, rid, meta: (attached.append(meta) or True),
        attach_message_audio_by_msg_id=lambda cid, mid, meta: (attached.append(meta) or True),
    )
    on_demand.configure(
        get_conversation=lambda cid: conv_enc if cid == "conv-enc-s" else None,
        get_assistant_turn_messages=lambda cid, **kw: [msg_enc] if cid == "conv-enc-s" else [],
        decrypt_message=lambda m, k: {**m, "content": aes_gcm_decrypt(base64.b64decode(m["content_ciphertext"]), k).decode("utf-8")},
        unwrap_k_conv_wire=lambda wire: base64.b64decode(wire),
    )

    wire = base64.b64encode(k_conv).decode("ascii")

    async def _run() -> None:
        # 1) Cancel mid-stream: reads first PCM chunk then closes iterator -> upstream closed, NO cache persisted!
        s_cancel = await on_demand.prepare_message_audio_stream(
            "u-sec", conversation_id="conv-enc-s", msg_id="m-enc-s", k_conv_wire=wire,
        )
        got_pcm = False
        try:
            async for chunk in s_cancel:
                frames = _parse_binary_frames(chunk)
                if any(k == "pcm" for k, _ in frames):
                    got_pcm = True
                    break
        finally:
            await s_cancel.aclose()  # type: ignore[attr-defined]
        await asyncio.sleep(0.05)
        assert got_pcm is True
        assert closed_sessions >= 1
        assert len(uploaded) == 0
        assert len(attached) == 0

        # 2) Upstream error -> emits error frame, no cache persisted, recoverable!
        mode["behavior"] = "upstream_error"
        s_err = await on_demand.prepare_message_audio_stream(
            "u-sec", conversation_id="conv-enc-s", msg_id="m-enc-s", k_conv_wire=wire,
        )
        f_err = _parse_binary_frames(b"".join([c async for c in s_err]))
        assert any(k == "json" and p.get("type") == "error" for k, p in f_err)
        assert len(uploaded) == 0

        # 3) Empty audio -> emits error frame, no cache persisted, recoverable!
        mode["behavior"] = "empty"
        s_empty = await on_demand.prepare_message_audio_stream(
            "u-sec", conversation_id="conv-enc-s", msg_id="m-enc-s", k_conv_wire=wire,
        )
        f_empty = _parse_binary_frames(b"".join([c async for c in s_empty]))
        assert any(k == "json" and p.get("type") == "error" for k, p in f_empty)
        assert len(uploaded) == 0

        # 4) Recovery & encrypted stream success: zero plaintext alignment over wire, HMAC tag in metadata!
        mode["behavior"] = "ok"
        s_ok = await on_demand.prepare_message_audio_stream(
            "u-sec", conversation_id="conv-enc-s", msg_id="m-enc-s", k_conv_wire=wire,
        )
        f_ok = _parse_binary_frames(b"".join([c async for c in s_ok]))
        saved = [p for k, p in f_ok if k == "json" and p.get("type") == "audio_saved"]
        assert len(saved) == 1
        assert "alignment" not in saved[0]
        assert "alignment_ciphertext_b64" in saved[0]
        assert saved[0]["audio"]["encrypted"] is True
        assert saved[0]["audio"]["target_text_tag"].startswith("hmac:")
        assert "绝密" not in json.dumps(saved[0]["audio"], ensure_ascii=False)

        # 5) Selection streaming: ephemeral (0 new uploads, 0 new DB attaches), streams PCM + sync!
        uploads_before = len(uploaded)
        attaches_before = len(attached)
        s_sel = await on_demand.prepare_selection_audio_stream(
            "u-sec", conversation_id="conv-enc-s", text="选区任意前文片段。",
        )
        f_sel = _parse_binary_frames(b"".join([c async for c in s_sel]))
        assert any(k == "pcm" for k, _ in f_sel)
        assert any(k == "json" and p.get("type") == "sync" for k, p in f_sel)
        assert len(uploaded) == uploads_before
        assert len(attached) == attaches_before

    asyncio.run(_run())


def test_streaming_single_flight_dedup(monkeypatch: pytest.MonkeyPatch) -> None:
    created = 0
    gate = asyncio.Event()

    class _SlowSession(_FakeVolcSession):
        def __init__(self, settings: VolcTTSSettings, *, uid: str = "", connect_timeout: float = 10.0) -> None:
            nonlocal created
            created += 1
            super().__init__(settings, uid=uid, connect_timeout=connect_timeout)

        async def events(self):
            yield TTSEvent(kind="sentence_start", text="")
            yield TTSEvent(kind="audio", audio=b"\x05\x00" * 2400)
            await gate.wait()
            yield TTSEvent(kind="audio", audio=b"\x06\x00" * 2400)
            yield TTSEvent(kind="sentence_end", text="并发流式测试。")
            yield TTSEvent(kind="done", is_last=True)

    conv = {"id": "conv-sf-s", "user_id": "u-sfs", "encrypted": False}
    msg = {"_msg_id": "m-sfs", "run_id": "r-sfs", "role": "assistant", "content": "并发流式测试。", "metadata": {}}

    monkeypatch.setattr(on_demand, "VolcTTSSession", _SlowSession)
    monkeypatch.setattr(
        on_demand,
        "resolve_user_tts_settings",
        lambda uid: VolcTTSSettings(api_key="test-key", resource_id=V2_RESOURCE_ID, speaker=VOICE_A_SPEAKER_ID),
    )
    monkeypatch.setattr(audio_persist, "encode_pcm_to_mp3", lambda pcm, sr: b"ID3-SFS")
    monkeypatch.setattr(
        audio_persist,
        "_upload_bytes",
        lambda data, user_id, conv_id, tag_id, *, ext, content_type: f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/{user_id}/tts/{tag_id}.{ext}",
    )
    audio_persist.configure(
        get_conversation=lambda cid: conv,
        attach_message_audio=lambda cid, rid, meta: True,
        attach_message_audio_by_msg_id=lambda cid, mid, meta: True,
    )
    on_demand.configure(
        get_conversation=lambda cid: conv,
        get_assistant_turn_messages=lambda cid, **kw: [msg],
        decrypt_message=lambda m, k: m,
    )

    async def _run() -> None:
        s1 = await on_demand.prepare_message_audio_stream("u-sfs", conversation_id="conv-sf-s", msg_id="m-sfs")
        s2 = await on_demand.prepare_message_audio_stream("u-sfs", conversation_id="conv-sf-s", msg_id="m-sfs")

        async def _consume(it: Any) -> bytes:
            out: List[bytes] = []
            async for c in it:
                out.append(c)
                if not gate.is_set() and any(k == "pcm" for k, _ in _parse_binary_frames(c)):
                    gate.set()
            return b"".join(out)

        r1, r2 = await asyncio.gather(_consume(s1), _consume(s2))
        assert created == 1
        f1 = _parse_binary_frames(r1)
        f2 = _parse_binary_frames(r2)
        assert sum(len(p) for k, p in f1 if k == "pcm") == 9600
        assert sum(len(p) for k, p in f2 if k == "pcm") == 9600

    asyncio.run(_run())


def test_http_streaming_endpoints_and_hybrid_store_in_run_injection_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercises real FastAPI StreamingResponse routes (/api/tts/messages/synthesize/stream
    and /api/tts/selection/synthesize/stream) plus hybrid_store.get_assistant_turn_messages
    across multiple tool calls and an in-run user injection."""
    from agent.conversation_system.data import hybrid_store

    fake_conv_msgs = [
        {"_msg_id": "u-1", "role": "user", "content": "帮我查一下"},
        {"_msg_id": "a-1", "run_id": "r-inj", "role": "assistant", "content": "先查第一个工具。"},
        {"_msg_id": "t-1", "role": "tool", "content": "{}"},
        {"_msg_id": "u-inj", "role": "user", "arrival": "injection", "content": "顺便也看下状态"},
        {"_msg_id": "a-2", "run_id": "r-inj", "role": "assistant", "content": "再查第二个工具。"},
        {"_msg_id": "t-2", "role": "tool", "content": "{}"},
        {"_msg_id": "a-3", "run_id": "r-inj", "role": "assistant", "content": "最终完整结论在这里。", "metadata": {}},
    ]
    monkeypatch.setattr(hybrid_store, "get_conv_messages", lambda cid: fake_conv_msgs if cid == "conv-http" else [])
    turn = hybrid_store.get_assistant_turn_messages("conv-http", msg_id="a-3")
    assert [m["_msg_id"] for m in turn] == ["a-1", "a-2", "a-3"]

    conv = {"id": "conv-http", "user_id": "u-http", "encrypted": False}
    monkeypatch.setattr(on_demand, "VolcTTSSession", _FakeVolcSession)
    monkeypatch.setattr(
        on_demand,
        "resolve_user_tts_settings",
        lambda uid: VolcTTSSettings(api_key="test-key", resource_id=V2_RESOURCE_ID, speaker=VOICE_A_SPEAKER_ID),
    )
    monkeypatch.setattr(audio_persist, "encode_pcm_to_mp3", lambda pcm, sr: b"ID3-HTTP")
    monkeypatch.setattr(
        audio_persist,
        "_upload_bytes",
        lambda data, user_id, conv_id, tag_id, *, ext, content_type: f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/{user_id}/tts/{tag_id}.{ext}",
    )
    audio_persist.configure(
        get_conversation=lambda cid: conv if cid == "conv-http" else None,
        attach_message_audio=lambda cid, rid, meta: (fake_conv_msgs[-1]["metadata"].update({"audio": meta}) or True),
        attach_message_audio_by_msg_id=lambda cid, mid, meta: (fake_conv_msgs[-1]["metadata"].update({"audio": meta}) or True),
    )
    on_demand.configure(
        get_conversation=lambda cid: conv if cid == "conv-http" else None,
        get_assistant_turn_messages=hybrid_store.get_assistant_turn_messages,
        decrypt_message=lambda m, k: m,
    )

    app = FastAPI()
    app.include_router(tts_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: "u-http"

    with TestClient(app) as client:
        r_msg = client.post(
            "/api/tts/messages/synthesize/stream",
            json={"conversation_id": "conv-http", "msg_id": "a-3"},
        )
        assert r_msg.status_code == 200
        assert r_msg.headers.get("x-accel-buffering") == "no"
        frames = _parse_binary_frames(r_msg.content)
        ready = next(p for k, p in frames if k == "json" and p.get("type") == "ready")
        assert ready["target_block_idx"] == 2
        assert ready["block_count"] == 3
        assert any(k == "pcm" for k, _ in frames)
        saved = next(p for k, p in frames if k == "json" and p.get("type") == "audio_saved")
        assert saved["audio"]["scope"] == "final_block"
        assert saved["audio"]["target_block_idx"] == 2
        assert all(u["block_idx"] == 2 for u in saved["alignment"]["units"])

        # Second call hits cache with 0 synthesis
        r_hit = client.post(
            "/api/tts/messages/synthesize/stream",
            json={"conversation_id": "conv-http", "msg_id": "a-3"},
        )
        assert r_hit.status_code == 200
        hit_frames = _parse_binary_frames(r_hit.content)
        assert hit_frames[0][1]["type"] == "cached"

        # Selection streaming route
        r_sel = client.post(
            "/api/tts/selection/synthesize/stream",
            json={"conversation_id": "conv-http", "text": "先查第一个工具。"},
        )
        assert r_sel.status_code == 200
        assert r_sel.headers.get("x-accel-buffering") == "no"
        sel_frames = _parse_binary_frames(r_sel.content)
        assert any(k == "pcm" for k, _ in sel_frames)
        assert any(k == "json" and p.get("type") == "stream_end" for k, p in sel_frames)

        # Cross-account isolation returns 404 before streaming starts
        r_404 = client.post(
            "/api/tts/messages/synthesize/stream",
            json={"conversation_id": "conv-other", "msg_id": "a-3"},
        )
        assert r_404.status_code == 404


def test_word_level_alignment_handles_split_clauses_merged_headings_tn_repeats_and_unmatched() -> None:
    """Reproduces the real Doubao TTS 2.0 misalignment cases:
    - Heading merged with following paragraph/list item -> uses exact word boundary timestamps
    - Long list item split at comma into 2 subtitles -> stays inside same segment, ZERO shift to next items
    - Repeated list items, emoji surrogate pairs, and TN drift (`2026` -> `二零二六`)
    - Unmatched garbage subtitle -> skipped without fabricating fake units or corrupting cursor
    """
    md = (
        "# 排查与优化方案\n\n"
        "下面总结😀 2026 测试结果。\n\n"
        "- **第一点**：长段落包含 **加粗** 和逗号，需要观察字幕怎么切分。\n"
        "- **第二点**：确认配置。\n"
        "- **第三点**：确认配置。\n"
    )
    segs = extract_speakable_segments(md, block_idx=0)
    tracker = SessionAlignmentTracker(seg_idx=0, sample_rate=24000)
    for s in segs:
        tracker.record_fed(s)
    tracker.on_audio_bytes(24000 * 2 * 25)  # 25s PCM

    def _words(pairs: List[Tuple[str, float, float]]) -> Dict[str, Any]:
        return {"words": [{"word": w, "startTime": st, "endTime": et} for w, st, et in pairs]}

    # 1) Heading merged with paragraph (exact word boundary at 0.88s, NOT char ratio!) + TN `二零二六`
    u_live_1 = tracker.on_subtitle(
        "排查与优化方案下面总结二零二六测试结果。",
        _words([
            ("排", 0.0, 0.15), ("查", 0.15, 0.30), ("与", 0.30, 0.42),
            ("优", 0.42, 0.55), ("化", 0.55, 0.68), ("方", 0.68, 0.80), ("案", 0.80, 0.88),
            ("下", 0.88, 1.05), ("面", 1.05, 1.20), ("总", 1.20, 1.35), ("结", 1.35, 1.50),
            ("二", 1.50, 1.65), ("零", 1.65, 1.80), ("二", 1.80, 1.95), ("六", 1.95, 2.10),
            ("测", 2.10, 2.25), ("试", 2.25, 2.40), ("结", 2.40, 2.60), ("果。", 2.60, 2.90),
        ]),
    )
    assert len(u_live_1) == 2
    assert _utf16_slice(md, u_live_1[0].raw_start, u_live_1[0].raw_end) == "排查与优化方案"
    assert (u_live_1[0].start_ms, u_live_1[0].end_ms) == (0, 880)
    assert "2026" in _utf16_slice(md, u_live_1[1].raw_start, u_live_1[1].raw_end)
    assert (u_live_1[1].start_ms, u_live_1[1].end_ms) == (880, 2900)

    # 2) Corrupted/unrelated subtitle -> MUST NOT fabricate fake unit or shift cursor
    u_bad = tracker.on_subtitle("完全无关的乱码串", _words([("完全无关的乱码串", 2.95, 3.50)]))
    assert u_bad == []

    # 3) Long list item split at comma into TWO subtitles -> BOTH map inside seg[2], ZERO shift!
    u_live_2a = tracker.on_subtitle(
        "第一点：长段落包含 加粗 和逗号，",
        _words([
            ("第一点：", 3.60, 4.20), ("长段落包含", 4.20, 5.10), ("加粗", 5.10, 5.50), ("和逗号，", 5.50, 6.20),
        ]),
    )
    assert len(u_live_2a) == 1
    assert "和逗号" in _utf16_slice(md, u_live_2a[0].raw_start, u_live_2a[0].raw_end)
    assert "需要观察" not in _utf16_slice(md, u_live_2a[0].raw_start, u_live_2a[0].raw_end)
    assert (u_live_2a[0].start_ms, u_live_2a[0].end_ms) == (3600, 6200)

    u_live_2b = tracker.on_subtitle(
        "需要观察字幕怎么切分。",
        _words([("需要观察", 6.50, 7.30), ("字幕怎么切分。", 7.30, 8.60)]),
    )
    assert len(u_live_2b) == 1
    assert _utf16_slice(md, u_live_2b[0].raw_start, u_live_2b[0].raw_end) == "需要观察字幕怎么切分。"
    assert (u_live_2b[0].start_ms, u_live_2b[0].end_ms) == (6500, 8600)

    # 4) Repeated list items map monotonically to 2nd then 3rd item (never duplicating or skipping)
    u_live_3 = tracker.on_subtitle("第二点：确认配置。", _words([("第二点：", 9.0, 9.6), ("确认配置。", 9.6, 10.8)]))
    u_live_4 = tracker.on_subtitle("第三点：确认配置。", _words([("第三点：", 11.2, 11.8), ("确认配置。", 11.8, 13.0)]))
    assert "第二点" in _utf16_slice(md, u_live_3[0].raw_start, u_live_3[0].raw_end)
    assert "第三点" in _utf16_slice(md, u_live_4[0].raw_start, u_live_4[0].raw_end)
    assert u_live_3[0].raw_end < u_live_4[0].raw_start

    # Live incremental units == finalized persisted units bit-for-bit!
    all_live = u_live_1 + u_live_2a + u_live_2b + u_live_3 + u_live_4
    final_units, prec = tracker.finalize()
    assert prec == "subtitle"
    assert [(u.raw_start, u.raw_end, u.start_ms, u.end_ms) for u in all_live] == [
        (u.raw_start, u.raw_end, u.start_ms, u.end_ms) for u in final_units
    ]


def test_selection_stream_supports_long_from_here_to_end_tail_and_rejects_over_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Short-selection 'read from here to end' may stream a long single-block tail (>4000 chars, <=20000 chars)
    across multiple TTS sessions ephemerally (zero COS/DB writes) and still reject >20000 chars with 413."""
    _FakeVolcSession.created_count = 0
    monkeypatch.setattr(on_demand, "VolcTTSSession", _FakeVolcSession)
    monkeypatch.setattr(
        on_demand,
        "resolve_user_tts_settings",
        lambda _uid: VolcTTSSettings(
            api_key="test-key",
            resource_id=V2_RESOURCE_ID,
            speaker=VOICE_A_SPEAKER_ID,
            audio_format="pcm",
            sample_rate=24000,
        ),
    )
    monkeypatch.setattr(
        on_demand,
        "_get_conversation",
        lambda cid: {"id": cid, "user_id": "u-tail-1", "encrypted": False} if cid == "conv-tail" else None,
    )

    long_tail = ("这是一段用于测试从此处朗读至末尾的长回复句子。" * 210)  # ~4620 chars (> 4000, <= 20000)
    assert on_demand.MAX_SELECTION_TTS_CHARS < len(long_tail) <= on_demand.MAX_SELECTION_STREAM_TTS_CHARS

    async def _run() -> None:
        stream = await on_demand.prepare_selection_audio_stream(
            "u-tail-1",
            text=long_tail,
            conversation_id="conv-tail",
        )
        chunks: List[bytes] = []
        async for chunk in stream:
            chunks.append(chunk)
        frames = _parse_binary_frames(b"".join(chunks))
        seg_starts = [p.get("seg") for k, p in frames if k == "json" and p.get("type") == "seg_start"]
        assert len(seg_starts) >= 3  # partitioned across multiple <=1600-char batches
        assert any(k == "pcm" for k, _ in frames)
        assert any(k == "json" and p.get("type") == "stream_end" for k, p in frames)

        # Over MAX_SELECTION_STREAM_TTS_CHARS (20_000) -> 413 before streaming starts
        with pytest.raises(on_demand.HTTPException) as exc_info:
            await on_demand.prepare_selection_audio_stream(
                "u-tail-1",
                text="字" * (on_demand.MAX_SELECTION_STREAM_TTS_CHARS + 1),
                conversation_id="conv-tail",
            )
        assert exc_info.value.status_code == 413

    asyncio.run(_run())





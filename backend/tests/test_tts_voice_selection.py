"""Tests for Doubao TTS voice selection catalog, preference persistence, and real wire config forwarding."""
from __future__ import annotations

import asyncio
import json
import struct
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id
from subsystems.tts_system import api as tts_api
from subsystems.tts_system import audio_broker
from subsystems.tts_system import volc_client
from subsystems.tts_system import volc_protocol as proto
from subsystems.tts_system.voices import (
    OFFICIAL_DOUBAO_VOICES,
    TTS_SPEAKER_PREF_KEY,
    build_voices_payload,
    get_available_voices,
    normalize_speaker,
    resolve_user_tts_settings,
)
from subsystems.tts_system.volc_client import DEFAULT_SPEAKER, VolcTTSSettings
from subsystems.user_prefs_system import api as prefs_api


def _decode_client_event_frame(raw: bytes) -> tuple[int, Optional[str], Dict[str, Any]]:
    """Parse an outbound Volcengine v3 binary client event frame produced by build_client_event."""
    header_size = (raw[0] & 0x0F) * 4
    pos = header_size
    (event,) = struct.unpack(">i", raw[pos : pos + 4])
    pos += 4

    session_id: Optional[str] = None
    if event in (
        proto.EVENT_START_SESSION,
        proto.EVENT_CANCEL_SESSION,
        proto.EVENT_FINISH_SESSION,
        proto.EVENT_TASK_REQUEST,
    ):
        (sid_len,) = struct.unpack(">i", raw[pos : pos + 4])
        pos += 4
        session_id = raw[pos : pos + sid_len].decode("utf-8")
        pos += sid_len

    (payload_len,) = struct.unpack(">i", raw[pos : pos + 4])
    pos += 4
    payload = json.loads(raw[pos : pos + payload_len].decode("utf-8"))
    return event, session_id, payload


def _build_server_frame(
    *,
    msg_type: int,
    event: int,
    session_id: Optional[str] = None,
    body: bytes = b"",
) -> bytes:
    """Build a synthetic Volcengine v3 server frame for offline wire-protocol tests."""
    header = bytes(
        [
            (proto.PROTOCOL_VERSION << 4) | proto.HEADER_SIZE_UNITS,
            (msg_type << 4) | proto.FLAG_WITH_EVENT,
            (proto.SERIAL_NONE << 4) | proto.COMPRESS_NONE,
            0x00,
        ]
    )
    buf = bytearray(header)
    buf += struct.pack(">i", event)
    if event == proto.EVENT_CONNECTION_STARTED:
        cid = b"conn-test"
        buf += struct.pack(">i", len(cid)) + cid
        return bytes(buf)
    if session_id is not None:
        sid = session_id.encode("utf-8")
        buf += struct.pack(">i", len(sid)) + sid
    buf += struct.pack(">i", len(body)) + body
    return bytes(buf)


class _FakeVolcWS:
    """In-memory mock of Volcengine WebSocket capturing exact outbound headers and binary frames."""

    def __init__(self, url: str, headers: Dict[str, str], audio_chunk: bytes = b"\x01\x00" * 64) -> None:
        self.url = url
        self.headers = dict(headers)
        self.response_headers = {"X-Tt-Logid": "test-logid-voice"}
        self.sent_frames: List[bytes] = []
        self.decoded_events: List[tuple[int, Optional[str], Dict[str, Any]]] = []
        self._incoming: "asyncio.Queue[bytes]" = asyncio.Queue()
        self._audio_chunk = audio_chunk
        self.closed = False

    async def send(self, data: bytes) -> None:
        self.sent_frames.append(data)
        event, sid, payload = _decode_client_event_frame(data)
        self.decoded_events.append((event, sid, payload))
        if event == proto.EVENT_START_CONNECTION:
            await self._incoming.put(
                _build_server_frame(msg_type=proto.MSG_TYPE_FULL_SERVER, event=proto.EVENT_CONNECTION_STARTED)
            )
        elif event == proto.EVENT_START_SESSION:
            await self._incoming.put(
                _build_server_frame(
                    msg_type=proto.MSG_TYPE_FULL_SERVER,
                    event=proto.EVENT_SESSION_STARTED,
                    session_id=sid or "",
                    body=b"{}",
                )
            )
        elif event == proto.EVENT_TASK_REQUEST:
            await self._incoming.put(
                _build_server_frame(
                    msg_type=proto.MSG_TYPE_AUDIO_ONLY,
                    event=proto.EVENT_TTS_RESPONSE,
                    session_id=sid or "",
                    body=self._audio_chunk,
                )
            )
        elif event == proto.EVENT_FINISH_SESSION:
            await self._incoming.put(
                _build_server_frame(
                    msg_type=proto.MSG_TYPE_FULL_SERVER,
                    event=proto.EVENT_SESSION_FINISHED,
                    session_id=sid or "",
                    body=b"{}",
                )
            )

    async def recv(self) -> bytes:
        return await self._incoming.get()

    async def close(self) -> None:
        self.closed = True


class _MemoryRedis:
    """Minimal in-memory Redis double for isolated preference tests."""

    def __init__(self) -> None:
        self._store: Dict[str, str] = {}

    def exists(self, key: str) -> int:
        return 1 if key in self._store else 0

    def get(self, key: str) -> Optional[str]:
        return self._store.get(key)

    def set(self, key: str, value: Any, **_kwargs: Any) -> bool:
        self._store[key] = str(value)
        return True


def _make_app(user_id: str) -> FastAPI:
    app = FastAPI()
    app.include_router(prefs_api.router)
    app.include_router(tts_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: user_id
    return app


def test_voice_catalog_and_normalization():
    base = VolcTTSSettings(speaker=DEFAULT_SPEAKER)
    voices = get_available_voices(base)
    ids = [v.id for v in voices]
    assert DEFAULT_SPEAKER in ids
    assert len(ids) == len(OFFICIAL_DOUBAO_VOICES)

    # Valid speaker passes; empty / default / arbitrary string returns None
    assert normalize_speaker("zh_male_wennuanahu_moon_bigtts", settings=base) == "zh_male_wennuanahu_moon_bigtts"
    assert normalize_speaker("", settings=base) is None
    assert normalize_speaker("default", settings=base) is None
    assert normalize_speaker("not_a_real_speaker", settings=base) is None

    # Custom configured VOLC_TTS_SPEAKER is always included and valid
    custom_base = VolcTTSSettings(speaker="zh_female_custom_test_bigtts")
    custom_voices = get_available_voices(custom_base)
    assert custom_voices[0].id == "zh_female_custom_test_bigtts"
    assert normalize_speaker("zh_female_custom_test_bigtts", settings=custom_base) == "zh_female_custom_test_bigtts"

    # seed-tts-2.0 selects the official 2.0 (*_uranus_bigtts) catalog and rejects 1.0 speakers
    v2_base = VolcTTSSettings(
        resource_id="seed-tts-2.0",
        speaker="zh_female_vv_uranus_bigtts",
    )
    v2_voices = get_available_voices(v2_base)
    v2_ids = [v.id for v in v2_voices]
    assert v2_ids[0] == "zh_female_vv_uranus_bigtts"
    assert all(vid.endswith("_uranus_bigtts") for vid in v2_ids)
    assert normalize_speaker("zh_male_m191_uranus_bigtts", settings=v2_base) == "zh_male_m191_uranus_bigtts"
    assert normalize_speaker("zh_female_wanwanxiaohe_moon_bigtts", settings=v2_base) is None

    # Optional allowlist restricts catalog while keeping default speaker valid
    restricted = get_available_voices(
        base,
        allowed_speakers=["zh_female_cancan_mars_bigtts", "zh_male_yangguangqingnian_moon_bigtts"],
    )
    restricted_ids = [v.id for v in restricted]
    assert restricted_ids == [
        DEFAULT_SPEAKER,
        "zh_female_cancan_mars_bigtts",
        "zh_male_yangguangqingnian_moon_bigtts",
    ]
    assert (
        normalize_speaker(
            "zh_male_aojiaobazong_moon_bigtts",
            settings=base,
            allowed_speakers=["zh_female_cancan_mars_bigtts"],
        )
        is None
    )


def test_http_voices_and_layout_preferences_roundtrip(monkeypatch: pytest.MonkeyPatch):
    fake_r = _MemoryRedis()
    monkeypatch.setattr(redis_clients, "redis_client_user", fake_r)
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(lambda cls: cls(app_key="", access_key="", speaker=DEFAULT_SPEAKER)),
    )

    app = _make_app("test_voice_user")
    client = TestClient(app)

    # Initial state: default speaker, no saved override, configured=False
    r0 = client.get("/api/tts/voices")
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["engine"] == "volcengine_doubao"
    assert d0["configured"] is False
    assert d0["preference_key"] == TTS_SPEAKER_PREF_KEY
    assert d0["preference_scope"] == "account"
    assert d0["default_speaker"] == DEFAULT_SPEAKER
    assert d0["selected_speaker"] is None
    assert d0["effective_speaker"] == DEFAULT_SPEAKER
    assert any(v["id"] == DEFAULT_SPEAKER and v["is_default"] is True for v in d0["voices"])

    # Save a chosen voice via layout-preferences
    chosen = "zh_male_wennuanahu_moon_bigtts"
    save_res = client.post("/api/user/layout-preferences", json={TTS_SPEAKER_PREF_KEY: chosen})
    assert save_res.status_code == 200

    r1 = client.get("/api/tts/voices")
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["selected_speaker"] == chosen
    assert d1["effective_speaker"] == chosen

    # Reset back to server default by saving empty string
    reset_res = client.post("/api/user/layout-preferences", json={TTS_SPEAKER_PREF_KEY: ""})
    assert reset_res.status_code == 200
    r2 = client.get("/api/tts/voices")
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["selected_speaker"] is None
    assert d2["effective_speaker"] == DEFAULT_SPEAKER

    # Invalid value in Redis safely falls back to default
    fake_r.set("user_layout_preferences:test_voice_user", json.dumps({TTS_SPEAKER_PREF_KEY: "invalid_voice"}))
    payload = build_voices_payload("test_voice_user", redis_client=fake_r)
    assert payload["selected_speaker"] is None
    assert payload["effective_speaker"] == DEFAULT_SPEAKER


def test_run_tts_synthesizer_forwards_user_speaker_to_volc_wire_protocol(monkeypatch: pytest.MonkeyPatch):
    """End-to-end check: saved tts_speaker flows into RunTtsSynthesizer -> VolcTTSSession binary frames."""
    fake_r = _MemoryRedis()
    monkeypatch.setattr(redis_clients, "redis_client_user", fake_r)
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(
            lambda cls: cls(
                app_key="mock-app-key",
                access_key="mock-access-key",
                speaker=DEFAULT_SPEAKER,
            )
        ),
    )

    captured_sockets: List[_FakeVolcWS] = []

    async def fake_ws_connect(url: str, headers: Dict[str, str]) -> _FakeVolcWS:
        ws = _FakeVolcWS(url, headers)
        captured_sockets.append(ws)
        return ws

    monkeypatch.setattr(volc_client, "_ws_connect", fake_ws_connect)

    async def _run_case(expected_speaker: str, conv_id: str, run_id: str) -> None:
        hub = audio_broker.AudioHub()
        scheduler = audio_broker.UserSpeechScheduler()
        registry = audio_broker.SynthRegistry()
        ch = hub.register("u_wire", audio_broker.ChannelType.DESKTOP, {conv_id})
        synth = audio_broker.RunTtsSynthesizer(
            "u_wire", conv_id, run_id, hub, scheduler, registry
        )
        synth._persist_audio = False
        synth.feed("你好，这是音色传递测试。")
        synth.finish()
        assert synth._task is not None
        await asyncio.wait_for(synth._task, timeout=5.0)

        frames: List[str] = []
        while not ch.queue.empty():
            _, frame = ch.queue.get_nowait()
            frames.append(frame.kind)
        assert "speak_start" in frames
        assert "audio" in frames
        assert "speak_end" in frames

        ws = captured_sockets[-1]
        assert ws.headers["X-Api-Resource-Id"] == "volc.service_type.10029"
        start_events = [p for ev, _, p in ws.decoded_events if ev == proto.EVENT_START_SESSION]
        task_events = [p for ev, _, p in ws.decoded_events if ev == proto.EVENT_TASK_REQUEST]
        assert len(start_events) == 1
        assert len(task_events) == 1
        assert start_events[0]["req_params"]["speaker"] == expected_speaker
        assert task_events[0]["req_params"]["speaker"] == expected_speaker
        assert task_events[0]["req_params"]["text"] == "你好，这是音色传递测试。"

    # 1) Saved preference is forwarded
    fake_r.set(
        "user_layout_preferences:u_wire",
        json.dumps({TTS_SPEAKER_PREF_KEY: "zh_female_shuangkuaisisi_moon_bigtts"}),
    )
    asyncio.run(_run_case("zh_female_shuangkuaisisi_moon_bigtts", "c1", "r1"))

    # 2) Switching preference takes effect on the next run
    fake_r.set(
        "user_layout_preferences:u_wire",
        json.dumps({TTS_SPEAKER_PREF_KEY: "zh_male_yangguangqingnian_moon_bigtts"}),
    )
    asyncio.run(_run_case("zh_male_yangguangqingnian_moon_bigtts", "c1", "r2"))


def test_ws_tts_relay_uses_saved_speaker_and_optional_query_override(monkeypatch: pytest.MonkeyPatch):
    fake_r = _MemoryRedis()
    monkeypatch.setattr(redis_clients, "redis_client_user", fake_r)
    monkeypatch.setattr(tts_api, "get_user_id_from_token", lambda token, _r: "u_ws" if token == "tok" else None)
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(
            lambda cls: cls(
                app_key="mock-app-key",
                access_key="mock-access-key",
                speaker=DEFAULT_SPEAKER,
            )
        ),
    )

    captured_sockets: List[_FakeVolcWS] = []

    async def fake_ws_connect(url: str, headers: Dict[str, str]) -> _FakeVolcWS:
        ws = _FakeVolcWS(url, headers)
        captured_sockets.append(ws)
        return ws

    monkeypatch.setattr(volc_client, "_ws_connect", fake_ws_connect)

    fake_r.set(
        "user_layout_preferences:u_ws",
        json.dumps({TTS_SPEAKER_PREF_KEY: "zh_female_cancan_mars_bigtts"}),
    )

    app = _make_app("u_ws")
    client = TestClient(app)

    # Without ?speaker=, uses saved account preference
    with client.websocket_connect("/api/ws/tts?access_token=tok") as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["speaker"] == "zh_female_cancan_mars_bigtts"
        ws.send_json({"type": "text", "text": "测试句子。"})
        ws.send_json({"type": "finish"})
        pcm = ws.receive_bytes()
        assert len(pcm) > 0
        done = ws.receive_json()
        assert done["type"] == "done"

    last_ws = captured_sockets[-1]
    start_payload = [p for ev, _, p in last_ws.decoded_events if ev == proto.EVENT_START_SESSION][0]
    assert start_payload["req_params"]["speaker"] == "zh_female_cancan_mars_bigtts"

    # With valid ?speaker= override, forwards override speaker
    with client.websocket_connect(
        "/api/ws/tts?access_token=tok&speaker=zh_male_shaonianzixin_moon_bigtts"
    ) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["speaker"] == "zh_male_shaonianzixin_moon_bigtts"
        ws.send_json({"type": "cancel"})

    override_ws = captured_sockets[-1]
    override_payload = [p for ev, _, p in override_ws.decoded_events if ev == proto.EVENT_START_SESSION][0]
    assert override_payload["req_params"]["speaker"] == "zh_male_shaonianzixin_moon_bigtts"

    # Invalid override safely falls back to user's saved speaker
    resolved = resolve_user_tts_settings(
        "u_ws",
        override_speaker="bogus_speaker",
        redis_client=fake_r,
    )
    assert resolved.speaker == "zh_female_cancan_mars_bigtts"


def test_joint_single_winner_device_election_and_voice_selection(monkeypatch: pytest.MonkeyPatch):
    """Joint regression: per-device single-winner election + account-level tts_speaker preference."""
    fake_r = _MemoryRedis()
    monkeypatch.setattr(redis_clients, "redis_client_user", fake_r)
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(
            lambda cls: cls(
                app_key="mock-app-key",
                access_key="mock-access-key",
                speaker=DEFAULT_SPEAKER,
            )
        ),
    )

    captured_sockets: List[_FakeVolcWS] = []

    async def fake_ws_connect(url: str, headers: Dict[str, str]) -> _FakeVolcWS:
        ws = _FakeVolcWS(url, headers)
        captured_sockets.append(ws)
        return ws

    monkeypatch.setattr(volc_client, "_ws_connect", fake_ws_connect)

    async def _run() -> None:
        hub = audio_broker.AudioHub()
        scheduler = audio_broker.UserSpeechScheduler()
        registry = audio_broker.SynthRegistry()

        ch_mac1 = hub.register("u_joint", audio_broker.ChannelType.DESKTOP, {"c_joint"}, device_id="mac_1")
        ch_mac2 = hub.register("u_joint", audio_broker.ChannelType.DESKTOP, {"c_joint"}, device_id="mac_2")
        # Drain initial channel_status frames
        for ch in (ch_mac1, ch_mac2):
            while not ch.queue.empty():
                ch.queue.get_nowait()

        assert hub.is_winner("u_joint", ch_mac2)
        assert not hub.is_winner("u_joint", ch_mac1)

        # Run 1: mac_2 wins + account voice shuangkuaisisi
        fake_r.set(
            "user_layout_preferences:u_joint",
            json.dumps({TTS_SPEAKER_PREF_KEY: "zh_female_shuangkuaisisi_moon_bigtts"}),
        )
        s1 = audio_broker.RunTtsSynthesizer("u_joint", "c_joint", "r_joint_1", hub, scheduler, registry)
        s1._persist_audio = False
        s1.feed("第一台获胜设备播报。")
        s1.finish()
        assert s1._task is not None
        await asyncio.wait_for(s1._task, timeout=5.0)

        mac1_kinds: List[str] = []
        while not ch_mac1.queue.empty():
            mac1_kinds.append(ch_mac1.queue.get_nowait()[1].kind)
        mac2_kinds: List[str] = []
        while not ch_mac2.queue.empty():
            mac2_kinds.append(ch_mac2.queue.get_nowait()[1].kind)

        assert "audio" not in mac1_kinds
        assert "audio" in mac2_kinds
        ws1_start = [p for ev, _, p in captured_sockets[-1].decoded_events if ev == proto.EVENT_START_SESSION][0]
        assert ws1_start["req_params"]["speaker"] == "zh_female_shuangkuaisisi_moon_bigtts"

        # Activate mac_1 and switch account voice to wennuanahu
        hub.activate("u_joint", ch_mac1)
        for ch in (ch_mac1, ch_mac2):
            while not ch.queue.empty():
                ch.queue.get_nowait()

        fake_r.set(
            "user_layout_preferences:u_joint",
            json.dumps({TTS_SPEAKER_PREF_KEY: "zh_male_wennuanahu_moon_bigtts"}),
        )
        s2 = audio_broker.RunTtsSynthesizer("u_joint", "c_joint", "r_joint_2", hub, scheduler, registry)
        s2._persist_audio = False
        s2.feed("切换到第一台设备并更换音色。")
        s2.finish()
        assert s2._task is not None
        await asyncio.wait_for(s2._task, timeout=5.0)

        mac1_kinds2: List[str] = []
        while not ch_mac1.queue.empty():
            mac1_kinds2.append(ch_mac1.queue.get_nowait()[1].kind)
        mac2_kinds2: List[str] = []
        while not ch_mac2.queue.empty():
            mac2_kinds2.append(ch_mac2.queue.get_nowait()[1].kind)

        assert "audio" in mac1_kinds2
        assert "audio" not in mac2_kinds2
        ws2_start = [p for ev, _, p in captured_sockets[-1].decoded_events if ev == proto.EVENT_START_SESSION][0]
        assert ws2_start["req_params"]["speaker"] == "zh_male_wennuanahu_moon_bigtts"

    asyncio.run(_run())


def test_admin_tts_voices_and_preview_auth_and_non_mutation(monkeypatch: pytest.MonkeyPatch):
    """Admin TTS voice audition enforces admin auth, synthesizes WAV, surfaces errors, and never mutates prefs."""
    from subsystems.admin_system import api as admin_api
    from subsystems.tts_system.volc_client import VolcTTSError

    fake_r = _MemoryRedis()
    monkeypatch.setattr(redis_clients, "redis_client_user", fake_r)
    monkeypatch.setattr(admin_api, "ADMIN_USER_IDS", {"admin_u"}, raising=False)
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(
            lambda cls: cls(
                app_key="mock-app-key",
                access_key="mock-access-key",
                resource_id="seed-tts-2.0",
                speaker="zh_female_vv_uranus_bigtts",
            )
        ),
    )

    # Admin already has a saved preference; auditioning another speaker must NOT change it.
    fake_r.set(
        "user_layout_preferences:admin_u",
        json.dumps({TTS_SPEAKER_PREF_KEY: "zh_female_xiaohe_uranus_bigtts"}),
    )

    captured_sockets: List[_FakeVolcWS] = []

    async def fake_ws_connect(url: str, headers: Dict[str, str]) -> _FakeVolcWS:
        ws = _FakeVolcWS(url, headers, audio_chunk=b"\x02\x00" * 240)
        captured_sockets.append(ws)
        return ws

    monkeypatch.setattr(volc_client, "_ws_connect", fake_ws_connect)

    current_uid = {"value": "normal_u"}
    app = FastAPI()
    app.include_router(admin_api.router)
    app.dependency_overrides[admin_api.get_current_user_id] = lambda: current_uid["value"]
    client = TestClient(app)

    # Non-admin denied on both routes
    assert client.get("/api/admin/tts/voices").status_code == 403
    assert (
        client.post(
            "/api/admin/tts/preview",
            json={"speaker": "zh_male_m191_uranus_bigtts", "text": "你好"},
        ).status_code
        == 403
    )

    # Admin lists seed-tts-2.0 voices cleanly without default-suffix copy
    current_uid["value"] = "admin_u"
    res_list = client.get("/api/admin/tts/voices")
    assert res_list.status_code == 200
    data = res_list.json()
    assert data["resource_id"] == "seed-tts-2.0"
    assert data["configured"] is True
    assert len(data["voices"]) == 12
    assert all("默认音色" not in v["description"] and "豆包 2.0 推荐" not in v["description"] for v in data["voices"])

    # Admin previews another voice -> returns valid WAV, forwards exact speaker, leaves saved pref intact
    res_wav = client.post(
        "/api/admin/tts/preview",
        json={"speaker": "zh_male_m191_uranus_bigtts", "text": "管理员试听测试。"},
    )
    assert res_wav.status_code == 200
    assert res_wav.headers["content-type"].startswith("audio/wav")
    assert res_wav.headers["x-tts-speaker"] == "zh_male_m191_uranus_bigtts"
    assert res_wav.headers["x-tts-resource-id"] == "seed-tts-2.0"
    assert res_wav.headers["x-tts-logid"] == "test-logid-voice"
    assert res_wav.content[:4] == b"RIFF"
    assert res_wav.content[8:12] == b"WAVE"

    ws = captured_sockets[-1]
    start_payload = [p for ev, _, p in ws.decoded_events if ev == proto.EVENT_START_SESSION][0]
    task_payload = [p for ev, _, p in ws.decoded_events if ev == proto.EVENT_TASK_REQUEST][0]
    assert start_payload["req_params"]["speaker"] == "zh_male_m191_uranus_bigtts"
    assert task_payload["req_params"]["text"] == "管理员试听测试。"

    # Saved account preference must remain untouched
    saved_after = json.loads(fake_r.get("user_layout_preferences:admin_u") or "{}")
    assert saved_after[TTS_SPEAKER_PREF_KEY] == "zh_female_xiaohe_uranus_bigtts"

    # Invalid speaker returns 400 with structured detail
    res_bad = client.post(
        "/api/admin/tts/preview",
        json={"speaker": "zh_female_wanwanxiaohe_moon_bigtts", "text": "你好"},
    )
    assert res_bad.status_code == 400
    assert "不支持的音色" in res_bad.json()["detail"]

    # Upstream VolcTTSError surfaces exact code & message in 502 JSON
    async def fail_connect(self: Any) -> None:
        self.logid = "err-logid-5500"
        raise VolcTTSError(55000000, "resource ID is mismatched")

    monkeypatch.setattr(volc_client.VolcTTSSession, "connect", fail_connect)
    res_err = client.post(
        "/api/admin/tts/preview",
        json={"speaker": "zh_male_taocheng_uranus_bigtts", "text": "你好"},
    )
    assert res_err.status_code == 502
    err_json = res_err.json()
    assert err_json["error_code"] == 55000000
    assert "resource ID is mismatched" in err_json["detail"]
    assert err_json["logid"] == "err-logid-5500"

    # Missing credentials returns 503 cleanly without exposing secrets
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(
            lambda cls: cls(
                app_key="",
                access_key="",
                resource_id="seed-tts-2.0",
                speaker="zh_female_vv_uranus_bigtts",
            )
        ),
    )
    res_unconf = client.post(
        "/api/admin/tts/preview",
        json={"speaker": "zh_female_vv_uranus_bigtts", "text": "你好"},
    )
    assert res_unconf.status_code == 503
    assert "凭据" in res_unconf.json()["detail"]


def test_ws_admin_tts_preview_streams_first_chunk_before_synthesis_finishes(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify WS /api/ws/admin/tts/preview enforces admin auth, streams chunk #1 before done, and preserves prefs."""
    import time as _time
    from subsystems.admin_system import api as admin_api

    fake_r = _MemoryRedis()
    monkeypatch.setattr(redis_clients, "redis_client_user", fake_r)
    monkeypatch.setattr(admin_api, "redis_client_user", fake_r, raising=False)
    monkeypatch.setattr(admin_api, "ADMIN_USER_IDS", {"admin_ws"}, raising=False)
    monkeypatch.setattr(
        admin_api,
        "_get_user_id_from_token",
        lambda tok, _r: "admin_ws" if tok == "adm-tok" else ("normal_ws" if tok == "usr-tok" else None),
    )
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(
            lambda cls: cls(
                app_key="mock-app-key",
                access_key="mock-access-key",
                resource_id="seed-tts-2.0",
                speaker="zh_female_vv_uranus_bigtts",
            )
        ),
    )
    fake_r.set(
        "user_layout_preferences:admin_ws",
        json.dumps({TTS_SPEAKER_PREF_KEY: "zh_female_xiaohe_uranus_bigtts"}),
    )

    class _DelayedMultiChunkVolcWS(_FakeVolcWS):
        def __init__(self, url: str, headers: Dict[str, str]) -> None:
            super().__init__(url, headers)
            self._task_idx = 0
            self._delayed_tasks: List[asyncio.Task[None]] = []

        async def send(self, data: bytes) -> None:
            self.sent_frames.append(data)
            event, sid, payload = _decode_client_event_frame(data)
            self.decoded_events.append((event, sid, payload))
            if event == proto.EVENT_START_CONNECTION:
                await self._incoming.put(
                    _build_server_frame(msg_type=proto.MSG_TYPE_FULL_SERVER, event=proto.EVENT_CONNECTION_STARTED)
                )
            elif event == proto.EVENT_START_SESSION:
                await self._incoming.put(
                    _build_server_frame(
                        msg_type=proto.MSG_TYPE_FULL_SERVER,
                        event=proto.EVENT_SESSION_STARTED,
                        session_id=sid or "",
                        body=b"{}",
                    )
                )
            elif event == proto.EVENT_TASK_REQUEST:
                self._task_idx += 1
                idx = self._task_idx
                if idx == 1:
                    # First sentence audio arrives immediately
                    await self._incoming.put(
                        _build_server_frame(
                            msg_type=proto.MSG_TYPE_AUDIO_ONLY,
                            event=proto.EVENT_TTS_RESPONSE,
                            session_id=sid or "",
                            body=b"\x01\x00" * 480,
                        )
                    )
                else:
                    async def _emit_later(session_id_val: str) -> None:
                        await asyncio.sleep(0.15)
                        await self._incoming.put(
                            _build_server_frame(
                                msg_type=proto.MSG_TYPE_AUDIO_ONLY,
                                event=proto.EVENT_TTS_RESPONSE,
                                session_id=session_id_val,
                                body=b"\x02\x00" * 480,
                            )
                        )

                    self._delayed_tasks.append(asyncio.create_task(_emit_later(sid or "")))
            elif event == proto.EVENT_FINISH_SESSION:
                async def _finish_later(session_id_val: str) -> None:
                    if self._delayed_tasks:
                        await asyncio.gather(*self._delayed_tasks, return_exceptions=True)
                    await self._incoming.put(
                        _build_server_frame(
                            msg_type=proto.MSG_TYPE_FULL_SERVER,
                            event=proto.EVENT_SESSION_FINISHED,
                            session_id=session_id_val,
                            body=b"{}",
                        )
                    )

                asyncio.create_task(_finish_later(sid or ""))

    captured: List[_DelayedMultiChunkVolcWS] = []

    async def fake_ws_connect(url: str, headers: Dict[str, str]) -> _DelayedMultiChunkVolcWS:
        ws = _DelayedMultiChunkVolcWS(url, headers)
        captured.append(ws)
        return ws

    monkeypatch.setattr(volc_client, "_ws_connect", fake_ws_connect)

    app = FastAPI()
    app.include_router(admin_api.router)
    client = TestClient(app)

    # Unauthenticated -> 4401, non-admin -> 4403
    with pytest.raises(Exception):
        with client.websocket_connect("/api/ws/admin/tts/preview"):
            pass
    with pytest.raises(Exception):
        with client.websocket_connect("/api/ws/admin/tts/preview?access_token=usr-tok"):
            pass

    # Admin streams 2 sentences and receives chunk #1 clearly before done
    with client.websocket_connect("/api/ws/admin/tts/preview?access_token=adm-tok") as ws:
        ws.send_json(
            {
                "type": "preview",
                "speaker": "zh_male_m191_uranus_bigtts",
                "text": "第一句马上开始播放。第二句随后继续到达。",
            }
        )
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["speaker"] == "zh_male_m191_uranus_bigtts"
        assert ready["sample_rate"] == 24000

        chunk1 = ws.receive_bytes()
        t_chunk1 = _time.monotonic()
        assert len(chunk1) == 960

        chunk2 = ws.receive_bytes()
        t_chunk2 = _time.monotonic()
        assert len(chunk2) == 960

        done = ws.receive_json()
        t_done = _time.monotonic()
        assert done["type"] == "done"
        assert done["chunk_count"] == 2
        assert done["total_pcm_bytes"] == 1920
        assert (t_done - t_chunk1) >= 0.10
        assert t_chunk1 < t_chunk2 <= t_done
        assert done["first_chunk_ms"] < done["elapsed_ms"]

    # Saved account preference must remain unchanged
    saved_after = json.loads(fake_r.get("user_layout_preferences:admin_ws") or "{}")
    assert saved_after[TTS_SPEAKER_PREF_KEY] == "zh_female_xiaohe_uranus_bigtts"

    # Invalid speaker returns structured error frame
    with client.websocket_connect("/api/ws/admin/tts/preview?access_token=adm-tok") as ws:
        ws.send_json(
            {
                "type": "preview",
                "speaker": "zh_female_wanwanxiaohe_moon_bigtts",
                "text": "测试",
            }
        )
        err = ws.receive_json()
        assert err["type"] == "error"
        assert err["status_code"] == 400
        assert "不支持的音色" in err["detail"]

"""Tests for Doubao TTS voice selection catalog, preference persistence, and real wire config forwarding."""
from __future__ import annotations

import asyncio
import json
import struct
from typing import Any, Dict, List, Optional

import pytest
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient

from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id
from subsystems.tts_system import api as tts_api
from subsystems.tts_system import audio_broker
from subsystems.tts_system import volc_client
from subsystems.tts_system import volc_protocol as proto
from subsystems.tts_system.voices import (
    DEFAULT_TTS_SPEAKER,
    SUPPORTED_TTS_VOICES,
    TTS_SPEAKER_PREF_KEY,
    TTS_SPEECH_RATE_PREF_KEY,
    V2_RESOURCE_ID,
    VOICE_A_SPEAKER_ID,
    VOICE_B_SPEAKER_ID,
    build_voices_payload,
    get_available_voices,
    normalize_speaker,
    resolve_user_tts_settings,
)
from subsystems.tts_system.volc_client import VolcTTSSettings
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
    # Only two user-facing options: Voice A (知性灿灿 2.0) and Voice B (云舟 2.0)
    base = VolcTTSSettings(resource_id=V2_RESOURCE_ID, speaker="zh_female_vv_uranus_bigtts")
    voices = get_available_voices(base)
    assert [(v.id, v.name) for v in voices] == [
        (VOICE_A_SPEAKER_ID, "音色 A"),
        (VOICE_B_SPEAKER_ID, "音色 B"),
    ]
    assert len(voices) == len(SUPPORTED_TTS_VOICES) == 2
    assert DEFAULT_TTS_SPEAKER == VOICE_A_SPEAKER_ID

    # Only A and B are valid; empty / default / legacy 1.0 / former 2.0 (Vivi etc.) / arbitrary return None
    assert normalize_speaker(VOICE_A_SPEAKER_ID) == VOICE_A_SPEAKER_ID
    assert normalize_speaker(VOICE_B_SPEAKER_ID) == VOICE_B_SPEAKER_ID
    assert normalize_speaker("") is None
    assert normalize_speaker("default") is None
    assert normalize_speaker("zh_female_vv_uranus_bigtts") is None
    assert normalize_speaker("zh_female_xiaohe_uranus_bigtts") is None
    assert normalize_speaker("zh_female_wanwanxiaohe_moon_bigtts") is None
    assert normalize_speaker("zh_female_cancan_mars_bigtts") is None
    assert normalize_speaker("not_a_real_speaker") is None

    # Config with hidden/non-A/B speaker NEVER leaks as a hidden 3rd option or fallback
    hidden_cfg = VolcTTSSettings(
        resource_id="volc.service_type.10029",
        speaker="zh_female_vv_uranus_bigtts",
    )
    resolved_default = resolve_user_tts_settings("u_none", redis_client=_MemoryRedis(), base_settings=hidden_cfg)
    assert resolved_default.speaker == VOICE_A_SPEAKER_ID
    assert resolved_default.resource_id == V2_RESOURCE_ID


def test_http_voices_and_layout_preferences_roundtrip(monkeypatch: pytest.MonkeyPatch):
    fake_r = redis.Redis(db=7, decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", fake_r)
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(
            lambda cls: cls(
                app_key="",
                access_key="",
                resource_id=V2_RESOURCE_ID,
                speaker="zh_female_vv_uranus_bigtts",  # hidden config speaker must NOT leak
            )
        ),
    )

    app = _make_app("test_voice_user")
    client = TestClient(app)

    # Initial empty state: falls back deterministically to Voice A (never hidden config speaker)
    r0 = client.get("/api/tts/voices")
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["engine"] == "volcengine_doubao"
    assert d0["resource_id"] == V2_RESOURCE_ID
    assert d0["configured"] is False
    assert d0["preference_key"] == TTS_SPEAKER_PREF_KEY
    assert d0["preference_scope"] == "account"
    assert d0["default_speaker"] == VOICE_A_SPEAKER_ID
    assert d0["selected_speaker"] is None
    assert d0["effective_speech_rate"] == 0
    assert d0["effective_speaker"] == VOICE_A_SPEAKER_ID
    assert [(v["id"], v["name"], v["is_default"]) for v in d0["voices"]] == [
        (VOICE_A_SPEAKER_ID, "音色 A", True),
        (VOICE_B_SPEAKER_ID, "音色 B", False),
    ]

    # Save Voice B via layout-preferences
    save_res = client.post("/api/user/layout-preferences", json={TTS_SPEAKER_PREF_KEY: VOICE_B_SPEAKER_ID})
    assert save_res.status_code == 200
    rate_res = client.post("/api/user/layout-preferences", json={TTS_SPEECH_RATE_PREF_KEY: 100})
    assert rate_res.status_code == 200
    for invalid in (True, "25", 1.5, -51, 101):
        assert client.post("/api/user/layout-preferences", json={TTS_SPEECH_RATE_PREF_KEY: invalid}).status_code == 422

    r1 = client.get("/api/tts/voices")
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["selected_speaker"] == VOICE_B_SPEAKER_ID
    assert d1["effective_speaker"] == VOICE_B_SPEAKER_ID
    assert d1["effective_speech_rate"] == 100

    # Empty string resets back to Voice A
    reset_res = client.post("/api/user/layout-preferences", json={TTS_SPEAKER_PREF_KEY: ""})
    assert reset_res.status_code == 200
    r2 = client.get("/api/tts/voices")
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["selected_speaker"] is None
    assert d2["effective_speaker"] == VOICE_A_SPEAKER_ID

    # Historical / retired speakers in Redis deterministically fall back to Voice A
    for legacy in (
        "zh_female_vv_uranus_bigtts",
        "zh_female_wanwanxiaohe_moon_bigtts",
        "zh_female_cancan_mars_bigtts",
        "invalid_voice",
    ):
        fake_r.set("user_layout_preferences:test_voice_user", json.dumps({TTS_SPEAKER_PREF_KEY: legacy}))
        payload = build_voices_payload("test_voice_user", redis_client=fake_r)
        assert payload["selected_speaker"] is None
        assert payload["effective_speaker"] == VOICE_A_SPEAKER_ID
        resolved = resolve_user_tts_settings("test_voice_user", redis_client=fake_r)
        assert resolved.speaker == VOICE_A_SPEAKER_ID


def test_layout_preference_retry_preserves_other_device_write(monkeypatch: pytest.MonkeyPatch):
    client = redis.Redis(db=7, decode_responses=True)
    key = "user_layout_preferences:tts_rate_concurrency_test"
    read = prefs_api._read_json_pref
    intervened = False

    def read_with_concurrent_update(pipe, watched_key, default_factory):
        nonlocal intervened
        value = read(pipe, watched_key, default_factory)
        if not intervened:
            intervened = True
            client.set(key, json.dumps({TTS_SPEAKER_PREF_KEY: VOICE_B_SPEAKER_ID}))
        return value

    monkeypatch.setattr(prefs_api, "_read_json_pref", read_with_concurrent_update)
    saved = prefs_api._merge_layout_preferences(client, key, {TTS_SPEECH_RATE_PREF_KEY: 30})
    assert saved == {TTS_SPEAKER_PREF_KEY: VOICE_B_SPEAKER_ID, TTS_SPEECH_RATE_PREF_KEY: 30}
    assert json.loads(client.get(key)) == saved


def test_run_tts_synthesizer_forwards_user_speaker_to_volc_wire_protocol(monkeypatch: pytest.MonkeyPatch):
    """End-to-end check: A/B preference and legacy fallback flow into RunTtsSynthesizer -> VolcTTSSession binary frames."""
    fake_r = _MemoryRedis()
    monkeypatch.setattr(redis_clients, "redis_client_user", fake_r)
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(
            lambda cls: cls(
                app_key="mock-app-key",
                access_key="mock-access-key",
                resource_id=V2_RESOURCE_ID,
                speaker="zh_female_vv_uranus_bigtts",
            )
        ),
    )

    captured_sockets: List[_FakeVolcWS] = []

    async def fake_ws_connect(url: str, headers: Dict[str, str]) -> _FakeVolcWS:
        ws = _FakeVolcWS(url, headers)
        captured_sockets.append(ws)
        return ws

    monkeypatch.setattr(volc_client, "_ws_connect", fake_ws_connect)

    async def _run_case(expected_speaker: str, expected_rate: int, conv_id: str, run_id: str) -> None:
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
        assert ws.headers["X-Api-Resource-Id"] == V2_RESOURCE_ID
        start_events = [p for ev, _, p in ws.decoded_events if ev == proto.EVENT_START_SESSION]
        task_events = [p for ev, _, p in ws.decoded_events if ev == proto.EVENT_TASK_REQUEST]
        assert len(start_events) == 1
        assert len(task_events) == 1
        assert start_events[0]["req_params"]["speaker"] == expected_speaker
        assert start_events[0]["req_params"]["audio_params"]["speech_rate"] == expected_rate
        assert task_events[0]["req_params"]["audio_params"]["speech_rate"] == expected_rate
        assert task_events[0]["req_params"]["speaker"] == expected_speaker
        assert task_events[0]["req_params"]["text"] == "你好，这是音色传递测试。"

    # 1) Legacy preference deterministically falls back to Voice A
    fake_r.set(
        "user_layout_preferences:u_wire",
        json.dumps({TTS_SPEAKER_PREF_KEY: "zh_female_vv_uranus_bigtts"}),
    )
    asyncio.run(_run_case(VOICE_A_SPEAKER_ID, 0, "c1", "r1"))

    # 2) Switching preference to Voice B takes effect on the next run
    fake_r.set(
        "user_layout_preferences:u_wire",
        json.dumps({TTS_SPEAKER_PREF_KEY: VOICE_B_SPEAKER_ID, TTS_SPEECH_RATE_PREF_KEY: -50}),
    )
    asyncio.run(_run_case(VOICE_B_SPEAKER_ID, -50, "c1", "r2"))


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
                resource_id=V2_RESOURCE_ID,
                speaker="zh_female_vv_uranus_bigtts",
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
        json.dumps({TTS_SPEAKER_PREF_KEY: VOICE_B_SPEAKER_ID}),
    )

    app = _make_app("u_ws")
    client = TestClient(app)

    # Without ?speaker=, uses saved account preference (Voice B)
    with client.websocket_connect("/api/ws/tts?access_token=tok") as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["speaker"] == VOICE_B_SPEAKER_ID
        ws.send_json({"type": "text", "text": "测试句子。"})
        ws.send_json({"type": "finish"})
        pcm = ws.receive_bytes()
        assert len(pcm) > 0
        done = ws.receive_json()
        assert done["type"] == "done"

    last_ws = captured_sockets[-1]
    start_payload = [p for ev, _, p in last_ws.decoded_events if ev == proto.EVENT_START_SESSION][0]
    assert start_payload["req_params"]["speaker"] == VOICE_B_SPEAKER_ID

    # With valid ?speaker= override (Voice A), forwards Voice A
    with client.websocket_connect(
        f"/api/ws/tts?access_token=tok&speaker={VOICE_A_SPEAKER_ID}"
    ) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["speaker"] == VOICE_A_SPEAKER_ID
        ws.send_json({"type": "cancel"})

    override_ws = captured_sockets[-1]
    override_payload = [p for ev, _, p in override_ws.decoded_events if ev == proto.EVENT_START_SESSION][0]
    assert override_payload["req_params"]["speaker"] == VOICE_A_SPEAKER_ID

    # Invalid / retired override safely falls back to user's saved speaker (Voice B)
    resolved = resolve_user_tts_settings(
        "u_ws",
        override_speaker="zh_female_vv_uranus_bigtts",
        redis_client=fake_r,
    )
    assert resolved.speaker == VOICE_B_SPEAKER_ID


def test_joint_single_winner_device_election_and_voice_selection(monkeypatch: pytest.MonkeyPatch):
    """Joint regression: per-device single-winner election + account-level A/B tts_speaker preference."""
    fake_r = _MemoryRedis()
    monkeypatch.setattr(redis_clients, "redis_client_user", fake_r)
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(
            lambda cls: cls(
                app_key="mock-app-key",
                access_key="mock-access-key",
                resource_id=V2_RESOURCE_ID,
                speaker="zh_female_vv_uranus_bigtts",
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
        for ch in (ch_mac1, ch_mac2):
            while not ch.queue.empty():
                ch.queue.get_nowait()

        assert hub.is_winner("u_joint", ch_mac2)
        assert not hub.is_winner("u_joint", ch_mac1)

        # Run 1: mac_2 wins + empty/default preference -> Voice A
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
        assert ws1_start["req_params"]["speaker"] == VOICE_A_SPEAKER_ID

        # Activate mac_1 and switch account voice to Voice B
        hub.activate("u_joint", ch_mac1)
        for ch in (ch_mac1, ch_mac2):
            while not ch.queue.empty():
                ch.queue.get_nowait()

        fake_r.set(
            "user_layout_preferences:u_joint",
            json.dumps({TTS_SPEAKER_PREF_KEY: VOICE_B_SPEAKER_ID}),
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
        assert ws2_start["req_params"]["speaker"] == VOICE_B_SPEAKER_ID

    asyncio.run(_run())


def test_admin_tts_audition_routes_removed():
    """Admin TTS audition endpoints must be completely removed from admin_system."""
    from subsystems.admin_system import api as admin_api

    paths = {getattr(route, "path", "") for route in admin_api.router.routes}
    assert "/api/admin/tts/voices" not in paths
    assert "/api/admin/tts/preview" not in paths
    assert "/api/ws/admin/tts/preview" not in paths


@pytest.mark.parametrize("preview_speaker", (VOICE_A_SPEAKER_ID, VOICE_B_SPEAKER_ID))
def test_user_voice_preview_ws_and_mp3_strict_ab_and_non_mutation(
    monkeypatch: pytest.MonkeyPatch, preview_speaker: str,
):
    """User preview via WS /api/ws/tts?preview=1 and GET /api/tts/preview.mp3 enforces auth, A/B only, and never mutates prefs."""
    fake_r = _MemoryRedis()
    monkeypatch.setattr(redis_clients, "redis_client_user", fake_r)
    monkeypatch.setattr(tts_api, "get_user_id_from_token", lambda token, _r: "u_prev" if token == "usr-tok" else None)
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(
            lambda cls: cls(
                app_key="mock-app-key",
                access_key="mock-access-key",
                resource_id=V2_RESOURCE_ID,
                speaker="zh_female_vv_uranus_bigtts",
            )
        ),
    )

    # User currently has Voice B saved; auditioning Voice A must NEVER modify saved preference.
    fake_r.set(
        "user_layout_preferences:u_prev",
        json.dumps({TTS_SPEAKER_PREF_KEY: VOICE_B_SPEAKER_ID, TTS_SPEECH_RATE_PREF_KEY: 12}),
    )

    captured_sockets: List[_FakeVolcWS] = []

    async def fake_ws_connect(url: str, headers: Dict[str, str]) -> _FakeVolcWS:
        ws = _FakeVolcWS(url, headers)
        captured_sockets.append(ws)
        return ws

    monkeypatch.setattr(volc_client, "_ws_connect", fake_ws_connect)

    app = _make_app("u_prev")
    client = TestClient(app)

    # 1) WS preview rejects unauth and non-A/B speakers
    with pytest.raises(Exception):
        with client.websocket_connect(f"/api/ws/tts?preview=1&speaker={VOICE_A_SPEAKER_ID}"):
            pass
    with pytest.raises(Exception):
        with client.websocket_connect("/api/ws/tts?access_token=usr-tok&preview=1&speaker=zh_female_vv_uranus_bigtts"):
            pass

    with pytest.raises(Exception):
        with client.websocket_connect(
            f"/api/ws/tts?access_token=usr-tok&preview=1&speaker={VOICE_A_SPEAKER_ID}&speech_rate=101"
        ):
            pass
    assert client.get(
        f"/api/tts/preview.mp3?speaker={VOICE_A_SPEAKER_ID}&access_token=usr-tok&speech_rate=0.5"
    ).status_code == 422

    preview_text = "嗨，我是 Flops，你的智能助手。很高兴认识你，以后有什么事，就交给我吧。"
    assert [voice["preview_text"] for voice in client.get("/api/tts/voices").json()["voices"]] == [
        preview_text, preview_text,
    ]

    # 2) WS preview streams the requested voice without changing saved Voice B
    with client.websocket_connect(
        f"/api/ws/tts?access_token=usr-tok&preview=1&speaker={preview_speaker}&speech_rate=-50"
    ) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["speaker"] == preview_speaker
        ws.send_json({"type": "preview"})
        pcm = ws.receive_bytes()
        assert len(pcm) > 0
        done = ws.receive_json()
        assert done["type"] == "done"

    ws_start = [p for ev, _, p in captured_sockets[-1].decoded_events if ev == proto.EVENT_START_SESSION][0]
    assert ws_start["req_params"]["speaker"] == preview_speaker
    assert ws_start["req_params"]["audio_params"]["format"] == "pcm"
    assert ws_start["req_params"]["audio_params"]["speech_rate"] == -50
    assert [
        p["req_params"]["text"]
        for ev, _, p in captured_sockets[-1].decoded_events
        if ev == proto.EVENT_TASK_REQUEST
    ] == [preview_text]

    # 3) HTTP MP3 preview enforces auth and A/B only, streams MP3 with X-Accel-Buffering: no
    assert client.get(f"/api/tts/preview.mp3?speaker={preview_speaker}").status_code == 401
    assert (
        client.get(
            "/api/tts/preview.mp3?speaker=zh_female_vv_uranus_bigtts&access_token=usr-tok"
        ).status_code
        == 400
    )
    res_mp3 = client.get(f"/api/tts/preview.mp3?speaker={preview_speaker}&access_token=usr-tok&speech_rate=0")
    assert res_mp3.status_code == 200
    assert res_mp3.headers["content-type"].startswith("audio/mpeg")
    assert res_mp3.headers["x-accel-buffering"] == "no"
    assert res_mp3.headers["x-tts-speaker"] == preview_speaker
    assert len(res_mp3.content) > 0
    mp3_start = [p for ev, _, p in captured_sockets[-1].decoded_events if ev == proto.EVENT_START_SESSION][0]
    assert mp3_start["req_params"]["speaker"] == preview_speaker
    assert mp3_start["req_params"]["audio_params"]["format"] == "mp3"
    assert mp3_start["req_params"]["audio_params"]["speech_rate"] == 0
    assert [
        p["req_params"]["text"]
        for ev, _, p in captured_sockets[-1].decoded_events
        if ev == proto.EVENT_TASK_REQUEST
    ] == [preview_text]

    # 4) Account preference MUST remain Voice B
    raw_after = fake_r.get("user_layout_preferences:u_prev")
    assert raw_after is not None
    assert json.loads(raw_after)[TTS_SPEAKER_PREF_KEY] == VOICE_B_SPEAKER_ID
    assert json.loads(raw_after)[TTS_SPEECH_RATE_PREF_KEY] == 12

    # 5) Unconfigured credentials surface clear error on both WS preview and MP3 preview
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(lambda cls: cls(app_key="", access_key="", resource_id=V2_RESOURCE_ID)),
    )
    assert client.get(f"/api/tts/preview.mp3?speaker={VOICE_A_SPEAKER_ID}&access_token=usr-tok").status_code == 503
    with client.websocket_connect(
        f"/api/ws/tts?access_token=usr-tok&preview=1&speaker={VOICE_A_SPEAKER_ID}"
    ) as ws:
        err = ws.receive_json()
        assert err["type"] == "error"
        assert err["code"] == "not_configured"

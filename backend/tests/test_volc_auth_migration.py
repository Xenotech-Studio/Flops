"""Unit and contract tests for Volcengine Doubao X-Api-Key auth migration and legacy rollback."""
from __future__ import annotations

import asyncio
import gzip
import json
import struct
import sys
import types
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from infra import redis_clients
from subsystems.asr_system import api as asr_api
from subsystems.asr_system import volc_client as asr_client
from subsystems.asr_system import volc_protocol as asr_proto
from subsystems.asr_system.volc_client import (
    DEFAULT_RESOURCE_ID as ASR_DEFAULT_RESOURCE_ID,
    DEFAULT_WS_URL as ASR_DEFAULT_WS_URL,
    VolcASRError,
    VolcASRSession,
    VolcASRSettings,
)
from subsystems.tts_system import api as tts_api
from subsystems.tts_system import audio_broker
from subsystems.tts_system import volc_client as tts_client
from subsystems.tts_system import volc_protocol as tts_proto
from subsystems.tts_system.voices import (
    V2_RESOURCE_ID,
    VOICE_A_SPEAKER_ID,
    VOICE_B_SPEAKER_ID,
    build_voices_payload,
    resolve_user_tts_settings,
)
from subsystems.tts_system.volc_client import (
    DEFAULT_WS_URL as TTS_DEFAULT_WS_URL,
    VolcTTSError,
    VolcTTSSession,
    VolcTTSSettings,
)


def _install_mock_config(monkeypatch: pytest.MonkeyPatch, attrs: Dict[str, Any]) -> None:
    cfg = types.ModuleType("config")
    for k, v in attrs.items():
        setattr(cfg, k, v)
    monkeypatch.setitem(sys.modules, "config", cfg)
    for key in (
        "VOLC_ASR_API_KEY",
        "VOLC_ASR_APP_KEY",
        "VOLC_ASR_ACCESS_KEY",
        "VOLC_ASR_RESOURCE_ID",
        "VOLC_ASR_WS_URL",
        "VOLC_TTS_API_KEY",
        "VOLC_TTS_APP_KEY",
        "VOLC_TTS_ACCESS_KEY",
        "VOLC_TTS_RESOURCE_ID",
        "VOLC_TTS_WS_URL",
    ):
        monkeypatch.delenv(key, raising=False)


def _pack_asr_server_result(text: str, *, sequence: int, is_last: bool) -> bytes:
    payload = gzip.compress(
        json.dumps(
            {
                "result": {
                    "text": text,
                    "utterances": [
                        {"text": text, "definite": is_last, "start_time": 0, "end_time": 500}
                    ],
                }
            },
            ensure_ascii=False,
        ).encode("utf-8")
    )
    flags = asr_proto.FLAG_NEG_SEQ if is_last else asr_proto.FLAG_POS_SEQ
    seq = -abs(sequence) if is_last else sequence
    header = bytes(
        [
            (asr_proto.PROTOCOL_VERSION << 4) | asr_proto.HEADER_SIZE_UNITS,
            (asr_proto.MSG_TYPE_FULL_SERVER << 4) | flags,
            (asr_proto.SERIAL_JSON << 4) | asr_proto.COMPRESS_GZIP,
            0x00,
        ]
    )
    return header + struct.pack(">i", seq) + struct.pack(">I", len(payload)) + payload


def _pack_tts_server_frame(
    msg_type: int,
    event: int,
    payload: bytes,
    *,
    session_id: Optional[str] = None,
) -> bytes:
    header = bytes(
        [
            (tts_proto.PROTOCOL_VERSION << 4) | tts_proto.HEADER_SIZE_UNITS,
            (msg_type << 4) | tts_proto.FLAG_WITH_EVENT,
            (tts_proto.SERIAL_NONE if msg_type == tts_proto.MSG_TYPE_AUDIO_ONLY else tts_proto.SERIAL_JSON) << 4,
            0x00,
        ]
    )
    buf = bytearray(header)
    buf += struct.pack(">i", event)
    if session_id is not None:
        sid = session_id.encode("utf-8")
        buf += struct.pack(">i", len(sid))
        buf += sid
    buf += struct.pack(">I", len(payload))
    buf += payload
    return bytes(buf)


class _FakeASRWS:
    def __init__(self, url: str, headers: Dict[str, str], final_text: str = "测试语音") -> None:
        self.url = url
        self.headers = dict(headers)
        self.response_headers = {"X-Tt-Logid": "asr-mock-logid"}
        self.sent: List[bytes] = []
        self._incoming: asyncio.Queue[Optional[bytes]] = asyncio.Queue()
        self._final_text = final_text
        self.closed = False

    async def send(self, data: bytes) -> None:
        self.sent.append(data)
        if len(data) >= 2:
            msg_type = (data[1] >> 4) & 0xF
            flags = data[1] & 0xF
            if msg_type == asr_proto.MSG_TYPE_AUDIO_ONLY and flags == asr_proto.FLAG_NEG_SEQ:
                await self._incoming.put(_pack_asr_server_result(self._final_text, sequence=2, is_last=True))

    async def recv(self) -> bytes:
        item = await self._incoming.get()
        if item is None:
            raise EOFError("closed")
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            await self._incoming.put(None)


class _FakeTTSWS:
    def __init__(self, url: str, headers: Dict[str, str]) -> None:
        self.url = url
        self.headers = dict(headers)
        self.response_headers = {"X-Tt-Logid": "tts-mock-logid"}
        self._incoming: asyncio.Queue[Optional[bytes]] = asyncio.Queue()
        self._session_id = ""
        self.closed = False

    async def send(self, data: bytes) -> None:
        header_size = (data[0] & 0x0F) * 4
        (event,) = struct.unpack(">i", data[header_size : header_size + 4])
        pos = header_size + 4
        if event in (
            tts_proto.EVENT_START_SESSION,
            tts_proto.EVENT_FINISH_SESSION,
            tts_proto.EVENT_TASK_REQUEST,
        ):
            (sid_len,) = struct.unpack(">i", data[pos : pos + 4])
            pos += 4
            self._session_id = data[pos : pos + sid_len].decode("utf-8")
        if event == tts_proto.EVENT_START_CONNECTION:
            await self._incoming.put(_pack_tts_server_frame(tts_proto.MSG_TYPE_FULL_SERVER, tts_proto.EVENT_CONNECTION_STARTED, b"{}"))
        elif event == tts_proto.EVENT_START_SESSION:
            await self._incoming.put(
                _pack_tts_server_frame(
                    tts_proto.MSG_TYPE_FULL_SERVER,
                    tts_proto.EVENT_SESSION_STARTED,
                    b"{}",
                    session_id=self._session_id,
                )
            )
        elif event == tts_proto.EVENT_FINISH_SESSION:
            await self._incoming.put(
                _pack_tts_server_frame(
                    tts_proto.MSG_TYPE_AUDIO_ONLY,
                    tts_proto.EVENT_TTS_RESPONSE,
                    b"\x01\x02\x03\x04" * 8,
                    session_id=self._session_id,
                )
            )
            await self._incoming.put(
                _pack_tts_server_frame(
                    tts_proto.MSG_TYPE_FULL_SERVER,
                    tts_proto.EVENT_SESSION_FINISHED,
                    b"{}",
                    session_id=self._session_id,
                )
            )

    async def recv(self) -> bytes:
        item = await self._incoming.get()
        if item is None:
            raise EOFError("closed")
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            await self._incoming.put(None)


def test_asr_settings_precedence_and_legacy_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) New API Key takes priority even when legacy credentials stay in config for rollback.
    _install_mock_config(
        monkeypatch,
        {
            "VOLC_ASR_API_KEY": "  new-api-key  ",
            "VOLC_ASR_APP_KEY": "old-app-id",
            "VOLC_ASR_ACCESS_KEY": "old-access-token",
        },
    )
    cfg = VolcASRSettings.from_config()
    assert cfg.configured is True
    assert cfg.auth_mode == "api_key"
    assert cfg.api_key == "new-api-key"
    assert cfg.resource_id == ASR_DEFAULT_RESOURCE_ID
    assert cfg.ws_url == ASR_DEFAULT_WS_URL

    # 2) Emergency rollback: removing VOLC_ASR_API_KEY immediately falls back to legacy credentials.
    _install_mock_config(
        monkeypatch,
        {
            "VOLC_ASR_API_KEY": "",
            "VOLC_ASR_APP_KEY": "old-app-id",
            "VOLC_ASR_ACCESS_KEY": "old-access-token",
        },
    )
    rollback_cfg = VolcASRSettings.from_config()
    assert rollback_cfg.configured is True
    assert rollback_cfg.auth_mode == "legacy"

    # 3) Env fallback works when config.py does not define VOLC_ASR_API_KEY.
    _install_mock_config(
        monkeypatch,
        {"VOLC_ASR_APP_KEY": "old-app-id", "VOLC_ASR_ACCESS_KEY": "old-access-token"},
    )
    monkeypatch.setenv("VOLC_ASR_API_KEY", "env-api-key")
    env_cfg = VolcASRSettings.from_config()
    assert env_cfg.auth_mode == "api_key"
    assert env_cfg.api_key == "env-api-key"

    # 4) Whitespace-only or partial legacy config is rejected as unconfigured.
    _install_mock_config(monkeypatch, {"VOLC_ASR_API_KEY": "   ", "VOLC_ASR_APP_KEY": "only-app"})
    empty_cfg = VolcASRSettings.from_config()
    assert empty_cfg.configured is False
    assert empty_cfg.auth_mode == "none"


def test_asr_session_headers_never_mix_new_and_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: List[_FakeASRWS] = []

    async def fake_ws_connect(url: str, headers: Dict[str, str]) -> _FakeASRWS:
        ws = _FakeASRWS(url, headers)
        captured.append(ws)
        return ws

    monkeypatch.setattr(asr_client, "_ws_connect", fake_ws_connect)

    async def _run() -> None:
        # New API Key mode: only X-Api-Key is sent, never legacy headers.
        s_new = VolcASRSession(
            VolcASRSettings(api_key="k-new", app_key="old-app", access_key="old-tok"),
            uid="u1",
        )
        await s_new.connect()
        await s_new.close()
        ws_new = captured[-1]
        assert ws_new.url == ASR_DEFAULT_WS_URL
        assert ws_new.headers["X-Api-Key"] == "k-new"
        assert ws_new.headers["X-Api-Resource-Id"] == ASR_DEFAULT_RESOURCE_ID
        assert "X-Api-Connect-Id" in ws_new.headers
        assert "X-Api-Request-Id" in ws_new.headers
        assert "X-Api-App-Key" not in ws_new.headers
        assert "X-Api-Access-Key" not in ws_new.headers
        assert len(ws_new.sent) == 1  # full client request sent on connect

        # Emergency rollback mode: only legacy dual headers are sent, never X-Api-Key.
        s_old = VolcASRSession(
            VolcASRSettings(app_key="old-app", access_key="old-tok"),
            uid="u1",
        )
        await s_old.connect()
        await s_old.close()
        ws_old = captured[-1]
        assert ws_old.headers["X-Api-App-Key"] == "old-app"
        assert ws_old.headers["X-Api-Access-Key"] == "old-tok"
        assert "X-Api-Key" not in ws_old.headers

        # Unconfigured raises without attempting socket connection.
        s_none = VolcASRSession(VolcASRSettings(), uid="u1")
        with pytest.raises(VolcASRError):
            await s_none.connect()

    asyncio.run(_run())
    assert len(captured) == 2


def test_ws_asr_endpoint_uses_x_api_key_and_rejects_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: List[_FakeASRWS] = []

    async def fake_ws_connect(url: str, headers: Dict[str, str]) -> _FakeASRWS:
        ws = _FakeASRWS(url, headers, final_text="你好世界")
        captured.append(ws)
        return ws

    monkeypatch.setattr(asr_client, "_ws_connect", fake_ws_connect)
    monkeypatch.setattr(asr_api, "ws_access_token", lambda _ws: "tok")
    monkeypatch.setattr(asr_api, "get_user_id_from_token", lambda _tok, _r: "u-asr")
    monkeypatch.setattr(asr_api.redis_clients, "redis_client_user", object())

    app = FastAPI()
    app.include_router(asr_api.router)

    # Configured with new X-Api-Key
    monkeypatch.setattr(
        VolcASRSettings,
        "from_config",
        classmethod(lambda cls: cls(api_key="asr-single-key", app_key="old-app", access_key="old-tok")),
    )
    client = TestClient(app)
    with client.websocket_connect("/api/ws/asr?access_token=tok") as ws:
        assert ws.receive_json() == {"type": "ready"}
        ws.send_bytes(b"\x00\x00" * 160)
        ws.send_json({"type": "finish"})
        res = ws.receive_json()
        assert res["type"] == "result"
        assert res["text"] == "你好世界"
        assert res["last"] is True
        assert ws.receive_json() == {"type": "done"}

    assert len(captured) == 1
    assert captured[0].headers["X-Api-Key"] == "asr-single-key"
    assert "X-Api-App-Key" not in captured[0].headers
    assert "X-Api-Access-Key" not in captured[0].headers

    # Unconfigured closes with 1011
    monkeypatch.setattr(VolcASRSettings, "from_config", classmethod(lambda cls: cls()))
    with pytest.raises(Exception):
        with client.websocket_connect("/api/ws/asr?access_token=tok") as ws:
            ws.receive_json()


def test_tts_settings_precedence_shared_split_and_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) Shared single API Key: VOLC_ASR_API_KEY switches both ASR and TTS when VOLC_TTS_* is unset,
    #    even while old VOLC_ASR_APP_KEY / VOLC_ASR_ACCESS_KEY remain for emergency rollback.
    _install_mock_config(
        monkeypatch,
        {
            "VOLC_ASR_API_KEY": "shared-new-key",
            "VOLC_ASR_APP_KEY": "old-app",
            "VOLC_ASR_ACCESS_KEY": "old-tok",
        },
    )
    shared = VolcTTSSettings.from_config()
    assert shared.configured is True
    assert shared.auth_mode == "api_key"
    assert shared.api_key == "shared-new-key"

    # 2) Explicit VOLC_TTS_API_KEY overrides explicit legacy TTS keys and ASR API key.
    _install_mock_config(
        monkeypatch,
        {
            "VOLC_ASR_API_KEY": "asr-new-key",
            "VOLC_TTS_API_KEY": "tts-new-key",
            "VOLC_TTS_APP_KEY": "old-tts-app",
            "VOLC_TTS_ACCESS_KEY": "old-tts-tok",
        },
    )
    explicit = VolcTTSSettings.from_config()
    assert explicit.auth_mode == "api_key"
    assert explicit.api_key == "tts-new-key"

    # 3) Split migration: ASR uses new VOLC_ASR_API_KEY while TTS explicitly pins old dual keys.
    _install_mock_config(
        monkeypatch,
        {
            "VOLC_ASR_API_KEY": "asr-new-key",
            "VOLC_TTS_APP_KEY": "old-tts-app",
            "VOLC_TTS_ACCESS_KEY": "old-tts-tok",
        },
    )
    split = VolcTTSSettings.from_config()
    assert split.auth_mode == "legacy"
    assert split.api_key == ""
    assert split.app_key == "old-tts-app"
    assert split.access_key == "old-tts-tok"

    # 4) Emergency rollback: removing API keys reverts TTS to legacy ASR dual keys.
    _install_mock_config(
        monkeypatch,
        {
            "VOLC_ASR_API_KEY": "",
            "VOLC_ASR_APP_KEY": "old-app",
            "VOLC_ASR_ACCESS_KEY": "old-tok",
        },
    )
    rollback = VolcTTSSettings.from_config()
    assert rollback.auth_mode == "legacy"
    assert rollback.app_key == "old-app"
    assert rollback.access_key == "old-tok"

    # 5) Unconfigured
    _install_mock_config(monkeypatch, {})
    none_cfg = VolcTTSSettings.from_config()
    assert none_cfg.configured is False
    assert none_cfg.auth_mode == "none"


def test_tts_session_voices_preview_and_broker_use_x_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: List[_FakeTTSWS] = []

    async def fake_ws_connect(url: str, headers: Dict[str, str]) -> _FakeTTSWS:
        ws = _FakeTTSWS(url, headers)
        captured.append(ws)
        return ws

    monkeypatch.setattr(tts_client, "_ws_connect", fake_ws_connect)
    monkeypatch.setattr(redis_clients, "redis_client_user", None)

    base = VolcTTSSettings(api_key="tts-single-key", app_key="old-app", access_key="old-tok")
    payload = build_voices_payload("u1", base_settings=base)
    assert payload["configured"] is True
    assert payload["resource_id"] == V2_RESOURCE_ID

    async def _run() -> None:
        # Voice A & Voice B with X-Api-Key
        for speaker in (VOICE_A_SPEAKER_ID, VOICE_B_SPEAKER_ID):
            resolved = resolve_user_tts_settings("u1", override_speaker=speaker, base_settings=base)
            assert resolved.auth_mode == "api_key"
            assert resolved.resource_id == V2_RESOURCE_ID
            s = VolcTTSSession(resolved, uid="u1")
            await s.connect()
            await s.send_text("测试")
            await s.finish()
            audio = b"".join([ev.audio async for ev in s.events() if ev.kind == "audio"])
            await s.close()
            assert audio
            ws = captured[-1]
            assert ws.url == TTS_DEFAULT_WS_URL
            assert ws.headers["X-Api-Key"] == "tts-single-key"
            assert ws.headers["X-Api-Resource-Id"] == V2_RESOURCE_ID
            assert "X-Api-App-Key" not in ws.headers
            assert "X-Api-Access-Key" not in ws.headers

        # Legacy rollback headers
        s_old = VolcTTSSession(
            VolcTTSSettings(app_key="old-app", access_key="old-tok", resource_id=V2_RESOURCE_ID),
            uid="u1",
        )
        await s_old.connect()
        await s_old.close()
        ws_old = captured[-1]
        assert ws_old.headers["X-Api-App-Key"] == "old-app"
        assert ws_old.headers["X-Api-Access-Key"] == "old-tok"
        assert "X-Api-Key" not in ws_old.headers

        # Unconfigured raises
        with pytest.raises(VolcTTSError):
            await VolcTTSSession(VolcTTSSettings(), uid="u1").connect()

        # RunTtsSynthesizer (audio_broker) also emits X-Api-Key only
        monkeypatch.setattr(VolcTTSSettings, "from_config", classmethod(lambda cls: base))
        hub = audio_broker.AudioHub()
        sched = audio_broker.UserSpeechScheduler()
        reg = audio_broker.SynthRegistry()
        ch = hub.register("u1", audio_broker.ChannelType.DESKTOP, {"c1"})
        synth = audio_broker.RunTtsSynthesizer("u1", "c1", "r1", hub, sched, reg)
        synth._persist_audio = False
        synth.feed("你好。")
        synth.finish()
        assert synth._task is not None
        await asyncio.wait_for(synth._task, timeout=5.0)
        assert not ch.queue.empty()
        ws_broker = captured[-1]
        assert ws_broker.headers["X-Api-Key"] == "tts-single-key"
        assert ws_broker.headers["X-Api-Resource-Id"] == V2_RESOURCE_ID
        assert "X-Api-App-Key" not in ws_broker.headers
        assert "X-Api-Access-Key" not in ws_broker.headers

    asyncio.run(_run())

    # HTTP /api/tts/preview.mp3 also works with X-Api-Key
    monkeypatch.setattr(VolcTTSSettings, "from_config", classmethod(lambda cls: base))
    monkeypatch.setattr(tts_api, "_resolve_preview_user_id", lambda *_args: "u1")
    app = FastAPI()
    app.include_router(tts_api.router)
    client = TestClient(app)
    resp = client.get(f"/api/tts/preview.mp3?speaker={VOICE_A_SPEAKER_ID}")
    assert resp.status_code == 200
    assert len(resp.content) > 0
    ws_preview = captured[-1]
    assert ws_preview.headers["X-Api-Key"] == "tts-single-key"
    assert "X-Api-App-Key" not in ws_preview.headers
    assert "X-Api-Access-Key" not in ws_preview.headers

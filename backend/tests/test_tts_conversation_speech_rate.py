"""Tests for conversation-level TTS speech_rate override, priority, encryption boundary, and live/on-demand wiring."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
for p in (str(BACKEND), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from subsystems.auth_system.current_user import get_current_user_id  # noqa: E402
from subsystems.tts_system import api as tts_api  # noqa: E402
from subsystems.tts_system import audio_broker, voices  # noqa: E402
from subsystems.tts_system.voices import (  # noqa: E402
    TTS_SPEECH_RATE_PREF_KEY,
    V2_RESOURCE_ID,
    VOICE_A_SPEAKER_ID,
    resolve_user_tts_settings,
)
from subsystems.tts_system.volc_client import TTSEvent, VolcTTSSettings  # noqa: E402


class _MemoryRedis:
    def __init__(self) -> None:
        self.store: Dict[str, str] = {}

    def get(self, key: str) -> Optional[str]:
        return self.store.get(key)

    def set(self, key: str, value: str) -> None:
        self.store[key] = value


def test_conversation_speech_rate_priority_and_explicit_zero_override() -> None:
    fake_r = _MemoryRedis()
    fake_r.set("user_layout_preferences:u1", json.dumps({TTS_SPEECH_RATE_PREF_KEY: 50}))

    convs: Dict[str, Dict[str, Any]] = {
        "c_inherit": {"id": "c_inherit", "user_id": "u1", "meta": {}},
        "c_override": {"id": "c_override", "user_id": "u1", "meta": {"tts_speech_rate": 25}},
        "c_zero": {"id": "c_zero", "user_id": "u1", "meta": {"tts_speech_rate": 0}},
        "c_other_user": {"id": "c_other_user", "user_id": "u2", "meta": {"tts_speech_rate": 100}},
    }

    prev_get = voices._get_conversation  # pyright: ignore[reportPrivateUsage]
    voices.configure(get_conversation=lambda cid: convs.get(cid))
    try:
        base = VolcTTSSettings(api_key="k", resource_id=V2_RESOURCE_ID, speaker=VOICE_A_SPEAKER_ID)

        # 1) Inherit global default (50) when conversation override is unset
        s_inherit = resolve_user_tts_settings("u1", conversation_id="c_inherit", redis_client=fake_r, base_settings=base)
        assert s_inherit.speech_rate == 50

        # 2) Conversation override (25) beats global default (50)
        s_override = resolve_user_tts_settings("u1", conversation_id="c_override", redis_client=fake_r, base_settings=base)
        assert s_override.speech_rate == 25

        # 3) Explicit conversation override 0 (1.0x) MUST override global default (50), not fall back!
        s_zero = resolve_user_tts_settings("u1", conversation_id="c_zero", redis_client=fake_r, base_settings=base)
        assert s_zero.speech_rate == 0

        # 4) Request-level explicit override (e.g. preview) beats conversation override
        s_req = resolve_user_tts_settings(
            "u1", conversation_id="c_override", override_speech_rate=-25, redis_client=fake_r, base_settings=base
        )
        assert s_req.speech_rate == -25

        # 5) Other user's conversation MUST NOT leak into u1
        s_other = resolve_user_tts_settings("u1", conversation_id="c_other_user", redis_client=fake_r, base_settings=base)
        assert s_other.speech_rate == 50
    finally:
        voices._get_conversation = prev_get  # pyright: ignore[reportPrivateUsage]


def test_conversation_speech_rate_api_ownership_validation_and_encrypted_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.conversation_system.data import conversation as conv_dao

    conv_dao.init_schema()
    conv_id = "conv-enc-rate-test"
    other_conv_id = "conv-other-user-rate-test"
    conv_dao.save_conversation({
        "id": conv_id,
        "user_id": "u-owner",
        "title": None,
        "title_ciphertext": "ENC_TITLE_BLOB_V1",
        "encrypted": True,
        "k_conv_blob": "ENC_KCONV_BLOB_V1",
        "model": "openai/gpt-5",
        "meta": {"existing_flag": True},
        "created_at": 1700000000.0,
        "updated_at": 1700000100.0,
    })
    conv_dao.save_conversation({
        "id": other_conv_id,
        "user_id": "u-stranger",
        "title": "Other",
        "encrypted": False,
        "meta": {},
        "created_at": 1700000000.0,
        "updated_at": 1700000100.0,
    })

    fake_r = _MemoryRedis()
    fake_r.set("user_layout_preferences:u-owner", json.dumps({TTS_SPEECH_RATE_PREF_KEY: 50}))
    monkeypatch.setattr("infra.redis_clients.redis_client_user", fake_r)

    def _set_rate(uid: str, cid: str, rate: Optional[int]) -> bool:
        res = (
            conv_dao.patch_conversation_meta_fields(cid, uid, patch={"tts_speech_rate": rate})
            if rate is not None
            else conv_dao.patch_conversation_meta_fields(cid, uid, remove_fields=["tts_speech_rate"])
        )
        return res is not None

    prev_get = voices._get_conversation  # pyright: ignore[reportPrivateUsage]
    prev_set = voices._set_conversation_tts_speech_rate  # pyright: ignore[reportPrivateUsage]
    voices.configure(get_conversation=conv_dao.get_conversation, set_conversation_tts_speech_rate=_set_rate)

    app = FastAPI()
    app.include_router(tts_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: "u-owner"
    client = TestClient(app)

    try:
        # Initial GET: inherits global 50
        r0 = client.get(f"/api/tts/conversations/{conv_id}/speech-rate")
        assert r0.status_code == 200
        assert r0.json() == {
            "conversation_id": conv_id,
            "conversation_speech_rate": None,
            "global_speech_rate": 50,
            "effective_speech_rate": 50,
        }

        # Set explicit 0 (1.0x) on encrypted conversation WITHOUT k_conv_wire
        r1 = client.post(f"/api/tts/conversations/{conv_id}/speech-rate", json={"speech_rate": 0})
        assert r1.status_code == 200
        assert r1.json()["conversation_speech_rate"] == 0
        assert r1.json()["effective_speech_rate"] == 0

        # Verify encrypted fields, existing meta, and updated_at are completely untouched!
        row = conv_dao.get_conversation(conv_id)
        assert row is not None
        assert row["encrypted"] is True
        assert row["title_ciphertext"] == "ENC_TITLE_BLOB_V1"
        assert row["k_conv_blob"] == "ENC_KCONV_BLOB_V1"
        assert row["updated_at"] == 1700000100.0
        assert row["meta"]["existing_flag"] is True
        assert row["meta"]["tts_speech_rate"] == 0

        # Clear override back to null -> inherits global 50 again
        r2 = client.post(f"/api/tts/conversations/{conv_id}/speech-rate", json={"speech_rate": None})
        assert r2.status_code == 200
        assert r2.json()["conversation_speech_rate"] is None
        assert r2.json()["effective_speech_rate"] == 50

        # Validation errors: out of bounds, float, bool, missing key
        for bad in ({"speech_rate": 101}, {"speech_rate": -51}, {"speech_rate": 12.5}, {"speech_rate": True}, {}):
            rb = client.post(f"/api/tts/conversations/{conv_id}/speech-rate", json=bad)
            assert rb.status_code == 422

        # Cross-account isolation -> 404
        assert client.get(f"/api/tts/conversations/{other_conv_id}/speech-rate").status_code == 404
        assert client.post(f"/api/tts/conversations/{other_conv_id}/speech-rate", json={"speech_rate": 25}).status_code == 404
    finally:
        voices._get_conversation = prev_get  # pyright: ignore[reportPrivateUsage]
        voices._set_conversation_tts_speech_rate = prev_set  # pyright: ignore[reportPrivateUsage]


def test_live_audio_broker_emits_conversation_speech_rate_in_speak_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_settings: List[VolcTTSSettings] = []

    class _FakeSession:
        def __init__(self, settings: VolcTTSSettings, *, uid: str = "") -> None:
            captured_settings.append(settings)
            self.logid = "fake"

        async def connect(self) -> None:
            return None

        async def send_text(self, text: str) -> None:
            return None

        async def finish(self) -> None:
            return None

        async def events(self):
            yield TTSEvent(kind="audio", audio=b"\x01\x00" * 240)
            yield TTSEvent(kind="done", is_last=True)

        async def close(self) -> None:
            return None

    fake_r = _MemoryRedis()
    fake_r.set("user_layout_preferences:u-live", json.dumps({TTS_SPEECH_RATE_PREF_KEY: 0}))
    convs = {"c-live": {"id": "c-live", "user_id": "u-live", "meta": {"tts_speech_rate": 25}}}

    prev_get = voices._get_conversation  # pyright: ignore[reportPrivateUsage]
    voices.configure(get_conversation=lambda cid: convs.get(cid))
    monkeypatch.setattr("infra.redis_clients.redis_client_user", fake_r)
    monkeypatch.setattr(audio_broker, "VolcTTSSession", _FakeSession)
    monkeypatch.setattr(
        VolcTTSSettings,
        "from_config",
        classmethod(lambda cls: VolcTTSSettings(api_key="test-key", resource_id=V2_RESOURCE_ID, speaker=VOICE_A_SPEAKER_ID)),
    )

    async def _run() -> None:
        hub = audio_broker.AudioHub()
        sched = audio_broker.UserSpeechScheduler()
        reg = audio_broker.SynthRegistry()
        ch = hub.register("u-live", audio_broker.ChannelType.WEB, {"c-live"})
        synth = audio_broker.RunTtsSynthesizer("u-live", "c-live", "r-1", hub, sched, reg)
        reg.register(("u-live", "c-live"), synth)
        synth.feed("你好世界。")
        synth.finish()
        assert synth._task is not None  # pyright: ignore[reportPrivateUsage]
        await asyncio.wait_for(synth._task, timeout=5.0)  # pyright: ignore[reportPrivateUsage]

        frames = []
        while not ch.queue.empty():
            frames.append(ch.queue.get_nowait()[1])
        speak_starts = [f for f in frames if f.kind == "speak_start"]
        assert len(speak_starts) == 1
        assert speak_starts[0].meta is not None
        assert speak_starts[0].meta["speech_rate"] == 25
        assert captured_settings and captured_settings[0].speech_rate == 25

    try:
        asyncio.run(_run())
    finally:
        voices._get_conversation = prev_get  # pyright: ignore[reportPrivateUsage]

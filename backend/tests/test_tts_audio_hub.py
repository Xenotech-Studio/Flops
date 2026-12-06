"""Tests for AudioHub single-winner smart audio election and WS control guards."""
from __future__ import annotations

import asyncio
from threading import Event
from typing import Any, List, Tuple

from subsystems.tts_system.audio_broker import (
    AudioFrame,
    AudioHub,
    Channel,
    ChannelType,
    _ALL,
)


def _drain(ch: Channel) -> List[Tuple[str, AudioFrame]]:
    items: List[Tuple[str, AudioFrame]] = []
    while not ch.queue.empty():
        items.append(ch.queue.get_nowait())
    return items


def test_cross_tier_priority_and_fallback() -> None:
    hub = AudioHub()
    uid = "u-priority"

    web = hub.register(uid, ChannelType.WEB, {"c1"}, device_id="web_1")
    assert hub.is_winner(uid, web)
    assert hub.is_delivered(uid, "c1")
    assert [(f.kind, f.meta) for _, f in _drain(web)] == [
        ("channel_status", {"active": True}),
    ]

    desk = hub.register(uid, ChannelType.DESKTOP, {"c1", "c2"}, device_id="dev_1")
    assert hub.is_winner(uid, desk)
    assert not hub.is_winner(uid, web)
    assert [(f.kind, f.meta) for _, f in _drain(desk)] == [
        ("channel_status", {"active": True}),
    ]
    assert [(f.kind, f.meta) for _, f in _drain(web)] == [
        ("channel_status", {"active": False, "suppressed_by": "desktop"}),
    ]

    mob_single = hub.register(uid, ChannelType.MOBILE_SINGLE, {"c1"}, device_id="ios_1")
    assert hub.is_winner(uid, mob_single)
    assert [(f.kind, f.meta) for _, f in _drain(desk)] == [
        ("channel_status", {"active": False, "suppressed_by": "mobile_single"}),
    ]
    # Web stays suppressed, and its suppressed_by updates accurately to mobile_single.
    assert [(f.kind, f.meta) for _, f in _drain(web)] == [
        ("channel_status", {"active": False, "suppressed_by": "mobile_single"}),
    ]
    assert hub.is_delivered(uid, "c1") is True
    assert hub.is_delivered(uid, "c2") is False

    mob_bcast = hub.register(uid, ChannelType.MOBILE_BROADCAST, _ALL, device_id="ios_1")
    assert hub.is_winner(uid, mob_bcast)
    assert hub.is_delivered(uid, "c2") is True
    assert [(f.kind, f.meta) for _, f in _drain(mob_single)] == [
        ("channel_status", {"active": True}),
        ("channel_status", {"active": False, "suppressed_by": "mobile_broadcast"}),
    ]
    assert [(f.kind, f.meta) for _, f in _drain(desk)] == [
        ("channel_status", {"active": False, "suppressed_by": "mobile_broadcast"}),
    ]
    assert [(f.kind, f.meta) for _, f in _drain(web)] == [
        ("channel_status", {"active": False, "suppressed_by": "mobile_broadcast"}),
    ]

    # Audio is published strictly to the single winning channel.
    hub.publish(uid, "c1", AudioFrame(kind="audio", audio=b"\x01\x02"))
    assert len(_drain(mob_bcast)) == 2  # channel_status + audio
    assert _drain(mob_single) == []
    assert _drain(desk) == []
    assert _drain(web) == []

    # Unregistering mobile channels promotes Desktop cleanly.
    hub.unregister(uid, mob_bcast)
    assert hub.is_winner(uid, mob_single)
    _drain(mob_single)
    assert [(f.kind, f.meta) for _, f in _drain(desk)] == [
        ("channel_status", {"active": False, "suppressed_by": "mobile_single"}),
    ]
    hub.unregister(uid, mob_single)
    assert hub.is_winner(uid, desk)
    assert [(f.kind, f.meta) for _, f in _drain(desk)] == [
        ("channel_status", {"active": True}),
    ]


def test_same_tier_single_winner_prevents_simultaneous_playback() -> None:
    hub = AudioHub()
    uid = "u-same-tier"

    mac_a = hub.register(uid, ChannelType.DESKTOP, {"c1"}, device_id="dev_a")
    _drain(mac_a)

    mac_b = hub.register(uid, ChannelType.DESKTOP, {"c1"}, device_id="dev_b")
    assert hub.is_winner(uid, mac_b)
    assert not hub.is_winner(uid, mac_a)
    assert [(f.kind, f.meta) for _, f in _drain(mac_b)] == [
        ("channel_status", {"active": True}),
    ]
    assert [(f.kind, f.meta) for _, f in _drain(mac_a)] == [
        ("channel_status", {"active": False, "suppressed_by": "desktop"}),
    ]

    # Publish goes strictly to mac_b, never both Macs.
    hub.publish(uid, "c1", AudioFrame(kind="speak_start", run_id="r1"))
    hub.publish(uid, "c1", AudioFrame(kind="audio", run_id="r1", audio=b"\x00\x01"))
    assert [f.kind for _, f in _drain(mac_b)] == ["speak_start", "audio"]
    assert _drain(mac_a) == []

    # Focusing mac_a promotes mac_a and suppresses mac_b.
    hub.activate(uid, mac_a)
    assert hub.is_winner(uid, mac_a)
    assert not hub.is_winner(uid, mac_b)
    assert [(f.kind, f.meta) for _, f in _drain(mac_a)] == [
        ("channel_status", {"active": True}),
    ]
    assert [(f.kind, f.meta) for _, f in _drain(mac_b)] == [
        ("channel_status", {"active": False, "suppressed_by": "desktop"}),
    ]

    # Disconnecting mac_a falls back to mac_b.
    hub.unregister(uid, mac_a)
    assert hub.is_winner(uid, mac_b)
    assert [(f.kind, f.meta) for _, f in _drain(mac_b)] == [
        ("channel_status", {"active": True}),
    ]


def test_activate_never_overrides_higher_priority_tier() -> None:
    hub = AudioHub()
    uid = "u-no-escalation"

    desk = hub.register(uid, ChannelType.DESKTOP, {"c1"}, device_id="dev_a")
    mob = hub.register(uid, ChannelType.MOBILE_SINGLE, {"c1"}, device_id="ios_a")
    _drain(desk)
    _drain(mob)

    hub.activate(uid, desk)
    assert hub.is_winner(uid, mob)
    assert not hub.is_winner(uid, desk)
    assert _drain(desk) == []
    assert _drain(mob) == []


def test_only_enabled_devices_enter_election_and_disabled_device_unregisters() -> None:
    hub = AudioHub()
    uid = "u-disabled"

    # Neither Desktop nor Mobile registered -> Web wins.
    web = hub.register(uid, ChannelType.WEB, {"c1"}, device_id="web_1")
    assert hub.is_winner(uid, web)
    assert hub.is_delivered(uid, "c1") is True

    # Web disables local TTS -> unregisters -> no synthesis happens.
    hub.unregister(uid, web)
    assert hub.is_delivered(uid, "c1") is False


def test_ws_audio_global_winner_guarded_stop_and_activate(monkeypatch: Any) -> None:
    """Verify ws_audio_global honors device_id, activate, and winner-only stop_playback."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from subsystems.tts_system import api as tts_api
    from subsystems.tts_system import audio_broker

    fresh_hub = AudioHub()
    aborted: List[Tuple[str, Any]] = []
    stopped = Event()

    def abort(uid: str, cid: Any = None) -> int:
        aborted.append((uid, cid))
        stopped.set()
        return 1

    monkeypatch.setattr(audio_broker, "audio_hub", fresh_hub)
    monkeypatch.setattr(audio_broker, "abort_playback", abort)
    monkeypatch.setattr(tts_api, "ws_access_token", lambda _ws: "tok-1")
    monkeypatch.setattr(tts_api, "get_user_id_from_token", lambda _tok, _r: "u-ws")
    monkeypatch.setattr(tts_api.redis_clients, "redis_client_user", object())
    monkeypatch.setattr(tts_api, "_WS_PING_INTERVAL", 0.05)

    app = FastAPI()
    app.include_router(tts_api.router)
    with TestClient(app) as client:
        with client.websocket_connect("/api/ws/audio/global?access_token=tok-1&device_id=dev_1") as ws1:
            assert _receive_control(ws1)["type"] == "ready"
            ws1.send_json({"type": "register", "client": "desktop", "conversation_ids": ["c1"]})
            assert _receive_control(ws1) == {"type": "channel_status", "active": True}
            assert ws1.receive_json() == {"type": "ping"}

            with client.websocket_connect("/api/ws/audio/global?access_token=tok-1") as ws2:
                assert _receive_control(ws2)["type"] == "ready"
                ws2.send_json({
                    "type": "register",
                    "client": "desktop",
                    "device_id": "dev_2",
                    "conversation_ids": ["c1"],
                })
                assert _receive_control(ws2) == {"type": "channel_status", "active": True}
                assert _receive_control(ws1) == {
                    "type": "channel_status",
                    "active": False,
                    "suppressed_by": "desktop",
                }

                # Suppressed ws1 cannot abort ws2's playback.
                ws1.send_json({"type": "stop_playback", "conversation_id": "c1"})
                # Winning ws2 can abort playback.
                ws2.send_json({"type": "stop_playback", "conversation_id": "c1"})
                assert stopped.wait(timeout=2)
                # Activating ws1 promotes ws1 and suppresses ws2.
                ws1.send_json({"type": "activate"})
                assert _receive_control(ws1) == {"type": "channel_status", "active": True}
                assert _receive_control(ws2) == {
                    "type": "channel_status",
                    "active": False,
                    "suppressed_by": "desktop",
                }

    assert aborted == [("u-ws", "c1")]
    # Both sockets closed -> hub is empty.
    assert asyncio.run(_is_empty(fresh_hub, "u-ws"))


def _receive_control(ws: Any) -> dict[str, Any]:
    for _ in range(20):
        frame = ws.receive_json()
        if frame["type"] != "ping":
            return frame
    raise AssertionError("No audio control frame after 20 heartbeats")


async def _is_empty(hub: AudioHub, uid: str) -> bool:
    return not hub.is_delivered(uid, "c1")

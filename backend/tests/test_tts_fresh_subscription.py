"""Exercise the mobile WebSocket contract against the real TTS scheduler and hub."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from subsystems.tts_system import api, audio_broker as broker


class _Provider:
    """Echo the text submitted for synthesis as identifiable PCM in the test."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.text: list[str] = []
        self.finished = asyncio.Event()

    async def connect(self) -> None:
        pass

    async def send_text(self, text: str) -> None:
        self.text.append(text)

    async def finish(self) -> None:
        self.finished.set()

    async def events(self) -> Any:
        await self.finished.wait()
        yield SimpleNamespace(kind="audio", audio=" ".join(self.text).encode())

    async def close(self) -> None:
        pass


@pytest.fixture
def audio_app(monkeypatch: pytest.MonkeyPatch):
    hub = broker.AudioHub()
    scheduler = broker.UserSpeechScheduler()
    registry = broker.SynthRegistry()
    monkeypatch.setattr(broker, "audio_hub", hub)
    monkeypatch.setattr(broker, "VolcTTSSession", _Provider)
    monkeypatch.setattr(
        broker, "resolve_user_tts_settings",
        lambda _user: SimpleNamespace(configured=True, sample_rate=24000),
    )
    monkeypatch.setattr(api, "ws_access_token", lambda _ws: "test-token")
    monkeypatch.setattr(api, "get_user_id_from_token", lambda _token, _redis: "test-user")
    monkeypatch.setattr(api.redis_clients, "redis_client_user", object())

    app = FastAPI()
    app.include_router(api.router)
    return app, hub, scheduler, registry


def test_reconnected_phone_does_not_receive_queued_or_partially_buffered_text(audio_app) -> None:
    app, hub, scheduler, registry = audio_app

    async def new_run(run_id: str) -> broker.RunTtsSynthesizer:
        run = broker.RunTtsSynthesizer("test-user", "conv", run_id, hub, scheduler, registry)
        run._persist_audio = False
        return run

    async def finish_run(run: broker.RunTtsSynthesizer) -> None:
        run.finish()
        assert run._task is not None
        await asyncio.wait_for(run._task, timeout=3)

    mobile_url = "/api/ws/audio?conversation_id=conv&client=mobile&fresh_only=1"
    with TestClient(app) as client:
        portal = client.portal
        assert portal is not None
        with client.websocket_connect("/api/ws/audio/global?fresh_only=1") as desktop:
            assert "fresh_only" not in desktop.receive_json()
            desktop.send_json({"type": "register", "client": "desktop", "conversation_ids": ["conv"]})
            assert desktop.receive_json() == {"type": "channel_status", "active": True}
            with client.websocket_connect(mobile_url) as phone:
                assert phone.receive_json()["fresh_only"] is True
                assert phone.receive_json()["active"] is True
                assert desktop.receive_json()["active"] is False
            # Disconnect unregisters the phone; Desktop keeps its normal election role.
            assert desktop.receive_json()["active"] is True

            lock = scheduler.slot("test-user")
            portal.call(lock.acquire)
            queued = portal.call(new_run, "background-run")
            portal.call(queued.feed, "Queued while backgrounded!")
            portal.call(queued.feed, "Buffered before")

            with client.websocket_connect(mobile_url) as phone:
                assert phone.receive_json()["fresh_only"] is True
                assert phone.receive_json()["active"] is True
                assert desktop.receive_json()["active"] is False

                # The lock and the incomplete sentence both cross the phone's registration.
                portal.call(queued.feed, " foreground!")
                portal.call(queued.feed, "New text in the same synthesis segment!")
                portal.call(lock.release)
                portal.call(finish_run, queued)
                assert desktop.receive_json() == {"type": "channel_status", "active": True}
                assert desktop.receive_json()["run_id"] == "background-run"
                assert desktop.receive_bytes() == (
                    b"Queued while backgrounded! Buffered before foreground! "
                    b"New text in the same synthesis segment!"
                )
                assert desktop.receive_json()["type"] == "speak_end"

                fresh = portal.call(new_run, "foreground-run")
                portal.call(fresh.feed, "Produced after reconnect!")
                portal.call(finish_run, fresh)
                # Consume channel_status while asserting no old start, PCM or end precedes this start.
                event = phone.receive_json()
                while event["type"] == "channel_status":
                    event = phone.receive_json()
                assert event["type"] == "speak_start"
                assert event["run_id"] == "foreground-run"
                assert phone.receive_bytes() == b"Produced after reconnect!"
                assert phone.receive_json()["type"] == "speak_end"


def test_partial_sentence_keeps_its_original_cutoff_and_global_stays_eligible() -> None:
    async def check() -> None:
        hub = broker.AudioHub()
        run = broker.RunTtsSynthesizer(
            "test-user", "conv", "run", hub, broker.UserSpeechScheduler(), broker.SynthRegistry(),
        )
        run.feed("Started before")
        phone = hub.register("test-user", broker.ChannelType.MOBILE_SINGLE, {"conv"}, fresh_only=True)
        run.feed(" returning!")
        text, first_seq = run._text_q.get_nowait()
        assert text == "Started before returning!"
        assert phone.start_after_seq is not None
        assert first_seq < phone.start_after_seq
        hub.begin_burst("test-user", "conv", first_seq)
        assert not hub.is_winner("test-user", phone)
        hub.publish("test-user", "conv", broker.AudioFrame(kind="audio", audio=b"old"))
        assert all(frame.kind != "audio" for _, frame in list(phone.queue._queue))

        global_phone = hub.register("test-user", broker.ChannelType.MOBILE_BROADCAST, broker._ALL)
        assert hub.is_winner("test-user", global_phone)
        hub.publish("test-user", "conv", broker.AudioFrame(kind="speak_start"))
        hub.publish("test-user", "conv", broker.AudioFrame(kind="audio", audio=b"old"))
        assert [global_phone.queue.get_nowait()[1].kind for _ in range(3)] == [
            "channel_status", "speak_start", "audio",
        ]
        run.abort()
        assert run._task is not None
        await asyncio.gather(run._task, return_exceptions=True)

    asyncio.run(check())


@pytest.mark.parametrize("listener", ["desktop", "web", "legacy-mobile", "broadcast"])
@pytest.mark.parametrize("queued_before_reconnect", [False, True], ids=["partial-at-reconnect", "waiting-for-slot"])
def test_cross_conversation_old_burst_reaches_eligible_listener(
    audio_app, monkeypatch: pytest.MonkeyPatch, listener: str, queued_before_reconnect: bool,
) -> None:
    app, hub, scheduler, registry = audio_app
    monkeypatch.setattr(api, "_WS_PING_INTERVAL", 1)
    old_pcm = b"Background text!"
    new_pcm = b"Foreground text!"
    aborted = []
    provider_can_finish = asyncio.Event()
    waiting_for_slot = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting_for_slot.set()
            return await super().acquire()

    class PausedProvider(_Provider):
        async def events(self):
            await provider_can_finish.wait()
            async for event in super().events():
                yield event

    slot = ObservedLock()
    monkeypatch.setattr(scheduler, "slot", lambda _: slot)
    monkeypatch.setattr(broker, "VolcTTSSession", PausedProvider)
    monkeypatch.setattr(broker, "abort_playback", lambda user, cid: aborted.append((user, cid)))

    async def new_run(conv: str, name: str) -> broker.RunTtsSynthesizer:
        run = broker.RunTtsSynthesizer("test-user", conv, name, hub, scheduler, registry)
        run._persist_audio = False
        return run

    async def wait_for(event: asyncio.Event) -> None:
        await asyncio.wait_for(event.wait(), timeout=2)

    async def await_run(run: broker.RunTtsSynthesizer) -> None:
        assert run._task is not None
        await asyncio.wait_for(run._task, timeout=3)

    with TestClient(app) as client, ExitStack() as sockets:
        portal = client.portal
        assert portal is not None
        global_listener = listener in {"desktop", "broadcast"}
        if global_listener:
            other = sockets.enter_context(client.websocket_connect("/api/ws/audio/global?fresh_only=1"))
            registration = (
                {"type": "register", "client": "desktop", "conversation_ids": ["other"]}
                if listener == "desktop" else {"type": "register", "client": "mobile", "mode": "broadcast"}
            )
        else:
            legacy_client = "web" if listener == "web" else "mobile"
            extra = "&fresh_only=1" if listener == "web" else ""
            other = sockets.enter_context(client.websocket_connect(
                f"/api/ws/audio?conversation_id=other&client={legacy_client}{extra}"
            ))
        assert "fresh_only" not in other.receive_json()
        if global_listener:
            other.send_json(registration)
        assert other.receive_json()["active"] is True

        portal.call(slot.acquire)
        old = portal.call(new_run, "other", "background-run")
        if queued_before_reconnect:
            portal.call(old.feed, old_pcm.decode())
            portal.call(wait_for, waiting_for_slot)
        else:
            portal.call(old.feed, "Background")

        phone = sockets.enter_context(client.websocket_connect(
            "/api/ws/audio?conversation_id=phone&client=mobile&fresh_only=1"
        ))
        assert phone.receive_json()["fresh_only"] is True
        assert phone.receive_json()["active"] is (listener != "broadcast")
        if listener != "broadcast":
            assert other.receive_json()["active"] is False
        if not queued_before_reconnect:
            portal.call(old.feed, " text!")
            portal.call(wait_for, waiting_for_slot)
        # An activate on the same socket is ordered after both stop requests.
        def send_stops_then_activate(ws, requests: list[str | None]) -> None:
            for cid in requests:
                ws.send_json({"type": "stop_playback", "conversation_id": cid})
            ws.send_json({"type": "activate"})

        # Observe processing on each socket without guessing when a reader has run.
        processed = asyncio.Event()
        original_activate = hub.activate

        def record_activation(user, channel):
            original_activate(user, channel)
            processed.set()

        monkeypatch.setattr(hub, "activate", record_activation)
        # The idle election already favors the reconnected phone in three cases,
        # but a stop before the old burst acquires the slot must not cancel that burst.
        send_stops_then_activate(phone, ["other", "phone"])
        portal.call(wait_for, processed)
        assert aborted == []
        portal.call(processed.clear)
        portal.call(old.finish)
        portal.call(slot.release)

        if listener != "broadcast":
            assert other.receive_json()["active"] is True
            assert phone.receive_json()["active"] is False
        assert other.receive_json()["run_id"] == "background-run"

        send_stops_then_activate(phone, ["other", "phone"])
        portal.call(wait_for, processed)
        assert aborted == []
        portal.call(processed.clear)
        send_stops_then_activate(other, ["phone", "other", None])
        portal.call(wait_for, processed)
        assert aborted == [("test-user", "other"), ("test-user", "other")]

        portal.call(provider_can_finish.set)
        assert other.receive_bytes() == old_pcm
        assert other.receive_json()["type"] == "speak_end"
        portal.call(await_run, old)
        if listener in {"broadcast", "legacy-mobile"}:
            other.close()
            assert phone.receive_json()["active"] is True

        new = portal.call(new_run, "phone", "foreground-run")
        portal.call(new.feed, new_pcm.decode())
        portal.call(new.finish)
        portal.call(await_run, new)
        event = phone.receive_json()
        while event["type"] == "channel_status":
            event = phone.receive_json()
        assert (event["type"], event["run_id"]) == ("speak_start", "foreground-run")
        assert phone.receive_bytes() == new_pcm
        assert phone.receive_json()["type"] == "speak_end"


def test_cutoff_only_skip_keeps_later_burst_in_same_run(audio_app, monkeypatch: pytest.MonkeyPatch) -> None:
    _, hub, scheduler, registry = audio_app
    monkeypatch.setattr(broker, "_BURST_IDLE_GRACE", 0.02)
    skipped = asyncio.Event()
    original_feed_burst = broker.RunTtsSynthesizer._feed_burst

    async def observe_feed_burst(run, text, session):
        done = await original_feed_burst(run, text, session)
        if session is None:
            skipped.set()
        return done

    monkeypatch.setattr(broker.RunTtsSynthesizer, "_feed_burst", observe_feed_burst)

    async def check() -> None:
        run = broker.RunTtsSynthesizer("test-user", "phone", "run", hub, scheduler, registry)
        run._persist_audio = False
        run.feed("Old beginning")
        phone = hub.register("test-user", broker.ChannelType.MOBILE_SINGLE, {"phone"}, fresh_only=True)
        run.feed(" completed after reconnect!")
        run.feed("New sentence in the same old burst!")
        try:
            await asyncio.wait_for(skipped.wait(), timeout=2)
            assert not scheduler.slot("test-user").locked()
            assert phone.queue.get_nowait()[1].kind == "channel_status"
            assert phone.queue.empty()
            run.feed("Fresh burst!")
            run.finish()
            assert run._task is not None
            await asyncio.wait_for(run._task, timeout=2)
            frames = [phone.queue.get_nowait()[1] for _ in range(3)]
            assert [frame.kind for frame in frames] == ["speak_start", "audio", "speak_end"]
            assert frames[1].audio == b"Fresh burst!"
            assert phone.queue.empty()
        finally:
            run.abort()

    asyncio.run(check())


def test_provider_failure_drains_old_tasks_before_releasing_slot(audio_app, monkeypatch: pytest.MonkeyPatch) -> None:
    _, hub, scheduler, registry = audio_app

    async def check() -> None:
        old_sending = asyncio.Event()
        old_sender_done = asyncio.Event()
        fail_old_receiver = asyncio.Event()

        class FailFirstProvider(_Provider):
            opened = 0

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.old = self.opened == 0
                type(self).opened += 1

            async def connect(self):
                if not self.old:
                    assert old_sender_done.is_set()

            async def send_text(self, text):
                if not self.old:
                    await super().send_text(text)
                    return
                old_sending.set()
                try:
                    await asyncio.Future()
                finally:
                    old_sender_done.set()

            async def events(self):
                if self.old:
                    await fail_old_receiver.wait()
                    raise RuntimeError("synthetic provider failure")
                async for event in super().events():
                    yield event

        monkeypatch.setattr(broker, "VolcTTSSession", FailFirstProvider)
        broadcast = hub.register("test-user", broker.ChannelType.MOBILE_BROADCAST, broker._ALL)
        old = broker.RunTtsSynthesizer("test-user", "a", "old", hub, scheduler, registry)
        new = broker.RunTtsSynthesizer("test-user", "b", "new", hub, scheduler, registry)
        old._persist_audio = new._persist_audio = False
        old.feed("Old run!")
        await asyncio.wait_for(old_sending.wait(), timeout=2)
        new.feed("Next run!")
        new.finish()
        fail_old_receiver.set()
        try:
            assert new._task is not None
            await asyncio.wait_for(new._task, timeout=2)
            assert old_sender_done.is_set()
            frames = [broadcast.queue.get_nowait()[1] for _ in range(6)]
            assert [(frame.kind, frame.run_id) for frame in frames] == [
                ("channel_status", ""), ("speak_start", "old"), ("speak_end", "old"),
                ("speak_start", "new"), ("audio", "new"), ("speak_end", "new"),
            ]
            assert frames[4].audio == b"Next run!"
            assert not scheduler.slot("test-user").locked()
        finally:
            for run in (old, new):
                run.abort()
                if run._task is not None:
                    await asyncio.gather(run._task, return_exceptions=True)

    asyncio.run(check())

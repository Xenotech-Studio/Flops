"""Time-limited event-loop stack diagnostics with no source text or frame locals."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time


async def watch_loop_stalls(seconds: int, logger: logging.Logger) -> None:
    """Sample only the loop thread, at most three times per stall and 30 times total."""
    owner = threading.get_ident()
    deadline = time.monotonic() + seconds
    pulse = time.monotonic()
    stopped = threading.Event()

    def monitor() -> None:
        episode = pulse
        stages = (1, 5, 15)
        stage = 0
        emitted = 0
        while not stopped.wait(.1) and emitted < 30:
            now = time.monotonic()
            if now >= deadline:
                return
            last_pulse = pulse
            if episode != last_pulse:
                episode = last_pulse
                stage = 0
            lag = now - last_pulse
            if stage == len(stages) or lag < stages[stage]:
                continue
            stage += 1
            emitted += 1
            # CPython exposes blocked thread stacks through its diagnostic API.
            frame = sys._current_frames().get(owner)  # pyright: ignore[reportPrivateUsage]
            frames: list[str] = []
            while frame is not None and len(frames) < 40:
                code = frame.f_code
                frames.append(f"{os.path.basename(code.co_filename)}:{frame.f_lineno}:{code.co_name}")
                frame = frame.f_back
            logger.warning("[LOOPSTALL] lag=%.3fs stack=%s", lag, " <- ".join(frames))

    watcher = threading.Thread(target=monitor, name="flops-loop-stall", daemon=True)
    watcher.start()
    try:
        while time.monotonic() < deadline and watcher.is_alive():
            await asyncio.sleep(.05)
            pulse = time.monotonic()
    finally:
        stopped.set()

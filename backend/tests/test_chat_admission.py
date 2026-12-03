"""Chat admission must never outlive its holder (2026-12-02: a worker killed mid-reload left a
120 s Redis lock that failed the resumed run and blocked every send to that conversation)."""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from agent.conversation_system.admission import AdmissionBusy, AdmissionGate, NotOwner, ShardConfig, shard_of

BACKEND = Path(__file__).resolve().parents[1]


def test_one_admission_per_conversation_and_slots_are_dropped() -> None:
    async def main() -> None:
        gate = AdmissionGate()
        order: list[str] = []

        async def admit(name: str, hold: float) -> None:
            async with gate.admit("c1", timeout=None):
                order.append(f"{name}+")
                await asyncio.sleep(hold)
                order.append(f"{name}-")

        first = asyncio.ensure_future(admit("a", 0.05))
        await asyncio.sleep(0)
        with pytest.raises(AdmissionBusy):  # never-wait callers see the live holder
            async with gate.admit("c1", timeout=0):
                pass
        async with gate.admit("c2", timeout=0):  # other conversations are independent
            pass
        await asyncio.gather(first, admit("b", 0))
        assert order == ["a+", "a-", "b+", "b-"]
        assert gate.slot_count() == 0

    asyncio.run(main())


def test_timeout_cancel_and_reentry_do_not_leak_the_slot() -> None:
    async def main() -> None:
        gate = AdmissionGate()
        release = asyncio.Event()

        async def holder() -> None:
            async with gate.admit("c", timeout=None):
                with pytest.raises(AdmissionBusy):  # nested admission in the same task fails fast
                    async with gate.admit("c", timeout=None):
                        pass
                await release.wait()

        held = asyncio.ensure_future(holder())
        await asyncio.sleep(0)
        with pytest.raises(AdmissionBusy):
            async with gate.admit("c", timeout=0.01):
                pass
        waiter = asyncio.ensure_future(gate.admit("c", timeout=None).__aenter__())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        await held
        async with gate.admit("c", timeout=0):  # free again: nothing above kept it
            pass
        assert gate.slot_count() == 0

    asyncio.run(main())


def test_shard_routing_is_stable_and_refuses_foreign_conversations() -> None:
    assert shard_of("15cdff69f2b7b4924924110f2b5aa66c", 4) == shard_of("15cdff69f2b7b4924924110f2b5aa66c", 4)
    assert ShardConfig().owns("anything")
    foreign = next(c for c in ("a", "b", "c", "d", "e") if shard_of(c, 2) == 1)

    async def main() -> None:
        with pytest.raises(NotOwner):
            async with AdmissionGate(ShardConfig(count=2, index=0)).admit(foreign, timeout=0):
                pass

    asyncio.run(main())


def _claimer(lock_dir: Path, wait: float, then: str) -> "subprocess.Popen[str]":
    code = textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {str(BACKEND)!r})
        from pathlib import Path
        from agent.conversation_system.admission import ShardConfig, claim_shard
        try:
            claim_shard(Path({str(lock_dir)!r}), ShardConfig(), wait_seconds={wait})
        except RuntimeError:
            print("refused", flush=True); sys.exit(3)
        claim_shard(Path({str(lock_dir)!r}), ShardConfig())  # idempotent in-process
        print("claimed", flush=True)
        {then}
    """)
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)


def test_shard_lock_refuses_a_second_worker_and_dies_with_its_holder(tmp_path: Path) -> None:
    holder = _claimer(tmp_path, 1, "time.sleep(60)")
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "claimed"
        rival = _claimer(tmp_path, 0.3, "")
        assert rival.communicate(timeout=30)[0].strip() == "refused"
        os.kill(holder.pid, signal.SIGKILL)  # no shutdown hook runs, like a reload kill
        holder.wait(timeout=10)
        successor = _claimer(tmp_path, 0, "")
        assert successor.communicate(timeout=30)[0].strip() == "claimed"
    finally:
        if holder.poll() is None:
            os.kill(holder.pid, signal.SIGKILL)
            holder.wait(timeout=10)

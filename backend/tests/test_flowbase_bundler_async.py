"""Isolated async heartbeat and cancellation-lifecycle tests for FlowBase bundler.

Uses isolated temporary directories and normal valid source maps (plus a local temporary
sleeping helper script for deterministic mid-subprocess cancellation/timeout tests) —
zero production DB/Redis/network access and zero modification to sandbox security rules.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from agent.tools.flowbase import bundler


def _normal_html_sources(num_modules: int = 24) -> Dict[str, str]:
    imports = "\n".join(f'import {{ v{i} }} from "./mod/m{i}.js";' for i in range(num_modules))
    expr = " + ".join(f"v{i}" for i in range(num_modules))
    sources: Dict[str, str] = {
        "index.html": '<!doctype html><html><head><link rel="stylesheet" href="./app.css"></head>'
                      '<body><div id="root"></div><script type="module" src="./main.js"></script></body></html>',
        "app.css": "body { margin: 0; color: #222; }\n",
        "main.js": f"{imports}\ndocument.getElementById('root').textContent = String({expr});\n",
    }
    for i in range(num_modules):
        sources[f"mod/m{i}.js"] = f"export const v{i} = {i};\n"
    return sources


def _normal_react_sources() -> Dict[str, str]:
    return {
        "main.jsx": (
            'import React from "react";'
            'import { createRoot } from "react-dom/client";'
            'import App from "./App.jsx";'
            'createRoot(document.getElementById("root")).render(<App />);'
        ),
        "App.jsx": (
            'import React from "react";'
            'export default function App() { return <div>Hello FlowBase</div>; }'
        ),
    }


def _make_slow_script(tmp_path: Path, pid_file: Path, sleep_s: float = 3.0) -> str:
    script = tmp_path / "slow_esbuild.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        f"time.sleep({sleep_s!r})\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def test_bundle_app_offloads_workspace_disk_io_without_stalling_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert bundler.bundler_available(), "vendored esbuild binary must exist"
    work_tmp = tmp_path / "work"
    work_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work_tmp))

    async def _run() -> None:
        loop_tid = threading.get_ident()
        disk_tids: List[int] = []
        orig_makedirs = os.makedirs
        orig_rmtree = shutil.rmtree

        def slow_makedirs(name: str, mode: int = 0o777, exist_ok: bool = False) -> None:
            disk_tids.append(threading.get_ident())
            time.sleep(0.004)
            orig_makedirs(name, mode=mode, exist_ok=exist_ok)

        def slow_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
            disk_tids.append(threading.get_ident())
            time.sleep(0.040)
            orig_rmtree(path, *args, **kwargs)

        async def _measure(coro: Any) -> tuple[str, int, float]:
            intervals: List[float] = []
            ticks = 0
            stop = False

            async def hb() -> None:
                nonlocal ticks
                prev = time.perf_counter()
                while not stop:
                    await asyncio.sleep(0.005)
                    now = time.perf_counter()
                    intervals.append((now - prev) * 1000.0)
                    ticks += 1
                    prev = now

            hb_task = asyncio.create_task(hb())
            await asyncio.sleep(0.005)
            out = await coro
            stop = True
            await hb_task
            return out, ticks, max(intervals) if intervals else 0.0

        with (
            patch.object(bundler.os, "makedirs", slow_makedirs),
            patch.object(bundler.shutil, "rmtree", slow_rmtree),
        ):
            html, ticks_html, max_html = await _measure(bundler.bundle_app(_normal_html_sources(24)))
            react_html, ticks_react, max_react = await _measure(
                bundler.bundle_app(_normal_react_sources(), runtime="react-v1", name="Demo")
            )

        assert disk_tids and all(tid != loop_tid for tid in disk_tids)
        assert ticks_html >= 20, f"HTML bundle stalled event loop: only {ticks_html} ticks"
        assert max_html < 45.0, f"HTML bundle max heartbeat interval {max_html:.2f}ms"
        assert ticks_react >= 12, f"React bundle stalled event loop: only {ticks_react} ticks"
        assert max_react < 45.0, f"React bundle max heartbeat interval {max_react:.2f}ms"

        assert "<script type=\"module\">" in html and "<style>" in html and "<script src" not in html
        assert "<title>Demo</title>" in react_html and "Hello FlowBase" in react_html
        assert not list(work_tmp.iterdir())

    asyncio.run(_run())


def test_cancel_during_file_materialization_has_no_write_cleanup_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_tmp = tmp_path / "work"
    work_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work_tmp))

    async def _run() -> None:
        sources = _normal_html_sources(20)
        events: List[str] = []
        write_count = 0
        reached_third = threading.Event()
        esbuild_called = False
        orig_makedirs = os.makedirs
        orig_rmtree = shutil.rmtree

        def traced_makedirs(name: str, mode: int = 0o777, exist_ok: bool = False) -> None:
            nonlocal write_count
            write_count += 1
            events.append(f"write_start:{threading.get_ident()}")
            orig_makedirs(name, mode=mode, exist_ok=exist_ok)
            if write_count == 3:
                reached_third.set()
                time.sleep(0.06)
            events.append(f"write_end:{threading.get_ident()}")

        def traced_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
            events.append(f"rmtree:{threading.get_ident()}")
            orig_rmtree(path, *args, **kwargs)

        def fail_esbuild(*args: Any, **kwargs: Any) -> Any:
            nonlocal esbuild_called
            esbuild_called = True
            raise AssertionError("esbuild must not run after mid-write cancellation")

        with (
            patch.object(bundler.os, "makedirs", traced_makedirs),
            patch.object(bundler.shutil, "rmtree", traced_rmtree),
            patch.object(bundler, "_run_esbuild_sync", side_effect=fail_esbuild),
        ):
            task = asyncio.create_task(bundler.bundle_app(sources))
            deadline = time.perf_counter() + 2.0
            while not reached_third.is_set() and time.perf_counter() < deadline:
                await asyncio.sleep(0.005)
            assert reached_third.is_set()

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert not esbuild_called
        assert write_count < len(sources), "should stop writing remaining files after cancellation"
        # Every write must complete on the same owner thread strictly BEFORE rmtree starts.
        rmtree_indices = [idx for idx, ev in enumerate(events) if ev.startswith("rmtree:")]
        assert len(rmtree_indices) == 1
        assert rmtree_indices[0] == len(events) - 1
        owner_tids = {ev.split(":")[1] for ev in events}
        assert len(owner_tids) == 1
        assert events[-2].startswith("write_end:")
        assert not list(work_tmp.iterdir())

    asyncio.run(_run())


def test_cancel_during_subprocess_kills_child_before_cleanup_and_leaks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_tmp = tmp_path / "work"
    work_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work_tmp))
    pid_file = tmp_path / "child.pid"
    slow_bin = _make_slow_script(tmp_path, pid_file, sleep_s=3.0)

    async def _run() -> None:
        rmtree_child_alive: List[bool] = []
        orig_rmtree = shutil.rmtree

        def check_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
            if pid_file.exists():
                pid = int(pid_file.read_text().strip())
                try:
                    os.kill(pid, 0)
                    alive = True
                except ProcessLookupError:
                    alive = False
                rmtree_child_alive.append(alive)
            orig_rmtree(path, *args, **kwargs)

        with (
            patch.object(bundler, "_ESBUILD_BIN", slow_bin),
            patch.object(bundler.shutil, "rmtree", check_rmtree),
        ):
            task = asyncio.create_task(bundler.bundle_app(_normal_html_sources(3)))
            deadline = time.perf_counter() + 2.0
            while not pid_file.exists() and time.perf_counter() < deadline:
                await asyncio.sleep(0.005)
            assert pid_file.exists()

            t0 = time.perf_counter()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            cancel_elapsed = time.perf_counter() - t0

        assert cancel_elapsed < 0.8, f"cancellation took too long ({cancel_elapsed:.2f}s)"
        # Child process MUST already be dead & reaped before out_dir / tmp rmtree runs.
        assert rmtree_child_alive and all(not alive for alive in rmtree_child_alive)
        assert not list(work_tmp.iterdir())

    asyncio.run(_run())


def test_timeout_and_missing_binary_error_contracts_preserve_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_tmp = tmp_path / "work"
    work_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work_tmp))
    pid_file = tmp_path / "timeout_child.pid"
    slow_bin = _make_slow_script(tmp_path, pid_file, sleep_s=3.0)

    async def _run() -> None:
        # 1. Subprocess timeout raises BundleError with original format & cleans up temp dirs + child.
        with (
            patch.object(bundler, "_ESBUILD_BIN", slow_bin),
            patch.object(bundler, "_ESBUILD_TIMEOUT", 0.08),
        ):
            with pytest.raises(bundler.BundleError, match="打包超时"):
                await bundler.bundle_app(_normal_html_sources(2))
        assert not list(work_tmp.iterdir())
        if pid_file.exists():
            pid = int(pid_file.read_text().strip())
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)

        # 2. Missing esbuild binary raises BundleError & cleans up workspace temp dir.
        with patch.object(bundler, "_ESBUILD_BIN", None):
            with pytest.raises(bundler.BundleError, match="打包器不可用"):
                await bundler.bundle_app(_normal_html_sources(2))
        assert not list(work_tmp.iterdir())

    asyncio.run(_run())

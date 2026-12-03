"""Isolated async responsiveness, fail-closed validation, and cancellation tests for FlowTask placement.

Uses temporary directories and an in-memory fake browser client — zero real Chromium processes,
zero production repo/DB access, zero network traffic.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import threading
import time
from typing import Any
from unittest.mock import patch

import pytest

from agent.tools.flowtask import layout as flowtask_layout
from agent.tools.flowtask import placement


class _FakeBrowserClient:
    def __init__(self, response: dict[str, Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._response = response or {
            "results": [
                {"ok": True, "value": None},
                {"ok": True, "value": None},
                {"ok": True, "value": {"width": 1440, "height": 900, "taskCount": 2}},
                {"ok": True, "value": "data:image/jpeg;base64,/9j/4AAQSkZJRg=="},
            ]
        }

    async def session(
        self,
        steps: list[dict[str, Any]],
        *,
        opts: dict[str, Any],
        timeout: float,
    ) -> dict[str, Any]:
        self.calls.append({"steps": steps, "opts": opts, "timeout": timeout})
        await asyncio.sleep(0)
        return self._response


def _write_bundle(
    root: Path,
    *,
    js: str = "window.FlowtaskPlacement = {};",
    css: str = ".canvas { display: block; }",
    commit: str = "a" * 40,
    bundle_sha: str | None = None,
    css_sha: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    bundle_dir = root / "FlopsWeb" / "dist" / "task-placement"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "bundleSha256": bundle_sha if bundle_sha is not None else hashlib.sha256(js.encode()).hexdigest(),
        "cssSha256": css_sha if css_sha is not None else hashlib.sha256(css.encode()).hexdigest(),
        "coreCommit": commit,
    }
    (bundle_dir / "placement.js").write_text(js)
    (bundle_dir / "placement.css").write_text(css)
    (bundle_dir / "manifest.json").write_text(json.dumps(manifest))
    return bundle_dir, manifest


def test_evaluate_geometry_offloads_slow_disk_sha_and_git_without_stalling_heartbeat(tmp_path: Path) -> None:
    async def _run() -> None:
        commit = "1234567890abcdef" * 2 + "12345678"
        js_src = "window.FlowtaskPlacement = { ok: true };\n" + ("x" * (256 * 1024))
        css_src = ".ft { color: #111; }\n" + ("y" * (32 * 1024))
        bundle_dir, manifest = _write_bundle(tmp_path, js=js_src, css=css_src, commit=commit)
        fake_client = _FakeBrowserClient()

        loop_tid = threading.get_ident()
        worker_tids: list[int] = []
        orig_read_text = Path.read_text

        def slow_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            if self.name == "placement.js":
                worker_tids.append(threading.get_ident())
                time.sleep(0.08)
            return orig_read_text(self, *args, **kwargs)

        def slow_git(*args: Any, **kwargs: Any) -> str:
            worker_tids.append(threading.get_ident())
            time.sleep(0.08)
            return commit + "\n"

        intervals_ms: list[float] = []
        ticks = 0
        stop = False

        async def heartbeat() -> None:
            nonlocal ticks
            prev = time.perf_counter()
            while not stop:
                await asyncio.sleep(0.005)
                now = time.perf_counter()
                intervals_ms.append((now - prev) * 1000.0)
                ticks += 1
                prev = now

        payload = {"tasks": [{"id": "t1", "title": "测试任务"}]}

        with (
            patch.object(placement, "_BUNDLE_DIR", bundle_dir),
            patch.object(Path, "read_text", slow_read_text),
            patch.object(placement.subprocess, "check_output", slow_git),
            patch("agent.tools.browser_service.client.get_client", return_value=fake_client),
        ):
            hb = asyncio.create_task(heartbeat())
            await asyncio.sleep(0.005)
            result = await placement.evaluate_geometry("prepareCanvasScreenshot", payload)
            stop = True
            await hb

        assert worker_tids and all(tid != loop_tid for tid in worker_tids)
        assert ticks >= 18, f"event loop stalled; only {ticks} heartbeat ticks during ~160ms blocking load"
        assert max(intervals_ms) < 50.0, f"max heartbeat interval {max(intervals_ms):.2f}ms indicates event-loop blocking"

        assert result["rendererVersion"] == manifest
        assert result["imageDataUrl"] == "data:image/jpeg;base64,/9j/4AAQSkZJRg=="
        assert result["taskCount"] == 2

        assert len(fake_client.calls) == 1
        call = fake_client.calls[0]
        assert call["timeout"] == 60
        assert call["opts"] == {
            "locale": "zh-CN",
            "timeout_ms": 30000,
            "offline": True,
            "viewport": {"width": 1440, "height": 900},
        }
        steps = call["steps"]
        assert len(steps) == 4
        assert steps[0]["action"] == "evaluate" and json.dumps(css_src) in steps[0]["js"]
        assert steps[1]["action"] == "evaluate" and js_src in steps[1]["js"]
        assert steps[2]["action"] == "evaluate" and json.dumps(payload, ensure_ascii=True) in steps[2]["js"]
        assert steps[3] == {"action": "screenshot", "quality": 85}

    asyncio.run(_run())


def test_evaluate_geometry_real_temp_git_repo_and_no_caching_fail_closed(tmp_path: Path) -> None:
    async def _run() -> None:
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
        core_dir = tmp_path / "FlopsWeb" / "src" / "flowtask-core"
        core_dir.mkdir(parents=True, exist_ok=True)
        (core_dir / "index.js").write_text("export const version = 1;\n")
        subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)

        real_tree = subprocess.check_output(
            ["git", "rev-parse", "HEAD:FlopsWeb/src/flowtask-core"], cwd=tmp_path, text=True
        ).strip()
        bundle_dir, manifest = _write_bundle(tmp_path, commit=real_tree)
        fake_client = _FakeBrowserClient()

        with (
            patch.object(placement, "_BUNDLE_DIR", bundle_dir),
            patch("agent.tools.browser_service.client.get_client", return_value=fake_client),
        ):
            res = await placement.evaluate_geometry("prepareCanvasScreenshot", {"tasks": []})
            assert res["rendererVersion"] == manifest

            # Mutate bundle on disk: must fail closed immediately (no stale cache).
            (bundle_dir / "placement.js").write_text("window.FlowtaskPlacement = { tampered: true };")
            with pytest.raises(RuntimeError, match="artifact hash mismatch"):
                await placement.evaluate_geometry("prepareCanvasScreenshot", {"tasks": []})

    asyncio.run(_run())


def test_evaluate_geometry_validation_and_error_contracts(tmp_path: Path) -> None:
    async def _run() -> None:
        fake_client = _FakeBrowserClient()

        # 1. Unsupported method fails immediately before touching disk or browser client.
        with pytest.raises(ValueError, match="Unsupported geometry method"):
            await placement.evaluate_geometry("unknownMethod", {})

        # 2. Missing bundle raises FileNotFoundError.
        with (
            patch.object(placement, "_BUNDLE_DIR", tmp_path / "missing" / "dist" / "task-placement"),
            patch("agent.tools.browser_service.client.get_client", return_value=fake_client),
        ):
            with pytest.raises(FileNotFoundError):
                await placement.evaluate_geometry("prepareCanvasScreenshot", {"tasks": []})

        # 3. CSS hash mismatch fails closed.
        bundle_dir, _ = _write_bundle(tmp_path / "css_bad", css_sha="0" * 64)
        with (
            patch.object(placement, "_BUNDLE_DIR", bundle_dir),
            patch.object(placement.subprocess, "check_output", return_value=("a" * 40) + "\n"),
            patch("agent.tools.browser_service.client.get_client", return_value=fake_client),
        ):
            with pytest.raises(RuntimeError, match="artifact hash mismatch"):
                await placement.evaluate_geometry("prepareCanvasScreenshot", {"tasks": []})

        # 4. coreCommit mismatch fails closed.
        bundle_dir2, _ = _write_bundle(tmp_path / "commit_bad", commit="a" * 40)
        with (
            patch.object(placement, "_BUNDLE_DIR", bundle_dir2),
            patch.object(placement.subprocess, "check_output", return_value=("b" * 40) + "\n"),
            patch("agent.tools.browser_service.client.get_client", return_value=fake_client),
        ):
            with pytest.raises(RuntimeError, match="core version differs"):
                await placement.evaluate_geometry("prepareCanvasScreenshot", {"tasks": []})

        # 5. git CalledProcessError propagates intact.
        with (
            patch.object(placement, "_BUNDLE_DIR", bundle_dir2),
            patch.object(
                placement.subprocess,
                "check_output",
                side_effect=subprocess.CalledProcessError(128, ["git", "rev-parse"]),
            ),
            patch("agent.tools.browser_service.client.get_client", return_value=fake_client),
        ):
            with pytest.raises(subprocess.CalledProcessError):
                await placement.evaluate_geometry("prepareCanvasScreenshot", {"tasks": []})

        # 6. Malformed browser response raises RuntimeError.
        bad_client = _FakeBrowserClient(response={"results": [{"ok": True}, {"ok": False}, {"ok": True}, {"ok": True}]})
        with (
            patch.object(placement, "_BUNDLE_DIR", bundle_dir2),
            patch.object(placement.subprocess, "check_output", return_value=("a" * 40) + "\n"),
            patch("agent.tools.browser_service.client.get_client", return_value=bad_client),
        ):
            with pytest.raises(RuntimeError, match="Geometry measurement failed"):
                await placement.evaluate_geometry("prepareCanvasScreenshot", {"tasks": []})

        assert fake_client.calls == []

    asyncio.run(_run())


def test_evaluate_geometry_and_screenshot_handler_cancellation_semantics() -> None:
    async def _run() -> None:
        started = threading.Event()
        release = threading.Event()
        fake_client = _FakeBrowserClient()

        def blocking_load() -> tuple[str, str, dict[str, Any]]:
            started.set()
            release.wait(timeout=2.0)
            return "js", "css", {"coreCommit": "a" * 40}

        with (
            patch.object(placement, "load_renderer", side_effect=blocking_load),
            patch("agent.tools.browser_service.client.get_client", return_value=fake_client),
        ):
            task = asyncio.create_task(placement.evaluate_geometry("prepareCanvasScreenshot", {"tasks": []}))
            deadline = time.perf_counter() + 1.0
            while not started.is_set() and time.perf_counter() < deadline:
                await asyncio.sleep(0.005)
            assert started.is_set()

            t0 = time.perf_counter()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            cancel_ms = (time.perf_counter() - t0) * 1000.0
            release.set()

        # Coroutine cancels immediately without waiting for the blocked worker thread and never calls browser client.
        assert cancel_ms < 100.0
        assert fake_client.calls == []

        # Verify get_canvas_screenshot_handler does NOT swallow CancelledError into an error dict.
        started2 = threading.Event()
        release2 = threading.Event()

        def blocking_load2() -> tuple[str, str, dict[str, Any]]:
            started2.set()
            release2.wait(timeout=2.0)
            return "js", "css", {"coreCommit": "a" * 40}

        async def fake_read_project(user_id: str, project_id: str) -> list[dict[str, Any]]:
            return []

        with (
            patch.object(flowtask_layout, "read_project", side_effect=fake_read_project),
            patch.object(placement, "load_renderer", side_effect=blocking_load2),
            patch("agent.tools.browser_service.client.get_client", return_value=fake_client),
        ):
            htask = asyncio.create_task(
                flowtask_layout.get_canvas_screenshot_handler("u1", "tok", project_id="p1")
            )
            deadline = time.perf_counter() + 1.0
            while not started2.is_set() and time.perf_counter() < deadline:
                await asyncio.sleep(0.005)
            assert started2.is_set()
            htask.cancel()
            with pytest.raises(asyncio.CancelledError):
                await htask
            release2.set()

        assert fake_client.calls == []

    asyncio.run(_run())


def test_non_screenshot_methods_bypass_renderer_and_browser() -> None:
    async def _run() -> None:
        with patch.object(placement, "load_renderer", side_effect=AssertionError("must not call load_renderer")):
            res = await placement.evaluate_geometry("getCanvasLayout", {"tasks": []})
        assert isinstance(res, dict)
        assert res.get("geometrySource") == "layout-model-v1"

    asyncio.run(_run())

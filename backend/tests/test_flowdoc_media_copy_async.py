"""Isolated async heartbeat, contract, and cancellation tests for FlowDoc media copy & video preview inheritance.

Uses in-memory fake FlowDoc get_item, fake COS copy, and fake Redis — zero outbound network
traffic, zero production Redis/COS access, and zero changes to security/permission checks.
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from agent.tools.flowdoc import tools as flowdoc_tools
from subsystems.video_preview_system import worker as vp_worker
from subsystems.video_preview_system.store_patch import (
    patch_url_preview_sidecar,
    read_url_preview_sidecar,
)

_SRC_VIDEO_URL = "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/u1/demo_clip.mov"
_SRC_MIRROR_URL = "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/u1/demo_clip.preview.h264.mp4"
_SRC_IMAGE_URL = "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/u1/abc123.png"


class _FakeSlowRedis:
    def __init__(self, delay_s: float = 0.015) -> None:
        self.delay_s = delay_s
        self.store: Dict[str, str] = {}
        self.tids: List[int] = []

    def get(self, key: str) -> str | None:
        self.tids.append(threading.get_ident())
        if self.delay_s:
            time.sleep(self.delay_s)
        return self.store.get(key)

    def set(self, key: str, value: str) -> bool:
        self.tids.append(threading.get_ident())
        if self.delay_s:
            time.sleep(self.delay_s)
        self.store[key] = value
        return True


def test_doc_attach_video_offloads_metadata_cos_and_preview_inheritance_without_stalling_heartbeat() -> None:
    async def _run() -> None:
        loop_tid = threading.get_ident()
        meta_tids: List[int] = []
        cos_tids: List[int] = []
        fake_redis = _FakeSlowRedis(delay_s=0.015)
        patch_url_preview_sidecar(
            fake_redis,
            _SRC_VIDEO_URL,
            {"state": "ready", "url": _SRC_MIRROR_URL, "kind": "h264_mp4", "source_codec": "hevc"},
        )
        fake_redis.tids.clear()

        async def fake_get_item(base_url: str, auth_header: str, did: str) -> Dict[str, Any]:
            await asyncio.sleep(0)
            return {"id": did, "type": "document", "title": "Spec"}

        def slow_get_upload_metadata(url: str) -> Dict[str, str]:
            meta_tids.append(threading.get_ident())
            time.sleep(0.020)
            return {"filename": "demo_clip.mov", "mime_type": "video/quicktime"}

        def slow_cos_copy(
            source_key: str,
            *,
            folder_name: str = "",
            object_name: str = "file.bin",
            bucket: str = "",
            source_bucket: str | None = None,
            source_region: str | None = None,
        ) -> Dict[str, Any]:
            cos_tids.append(threading.get_ident())
            time.sleep(0.075)
            dest_url = f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/{folder_name}/{object_name}"
            is_preview = object_name.endswith(".preview.h264.mp4")
            return {
                "url": dest_url,
                "size_bytes": 1_200_000 if is_preview else 4_500_000,
                "mime_type": "video/mp4" if is_preview else "video/quicktime",
            }

        intervals: List[float] = []
        ticks = 0
        stop = False

        async def heartbeat() -> None:
            nonlocal ticks
            prev = time.perf_counter()
            while not stop:
                await asyncio.sleep(0.005)
                now = time.perf_counter()
                intervals.append((now - prev) * 1000.0)
                ticks += 1
                prev = now

        with (
            patch.object(flowdoc_tools, "get_item", side_effect=fake_get_item),
            patch.object(flowdoc_tools, "get_upload_metadata", side_effect=slow_get_upload_metadata),
            patch.object(flowdoc_tools, "copy_object_to_cos_url", side_effect=slow_cos_copy),
            patch("infra.flow_upload.cos_upload.copy_object_to_cos_url", side_effect=slow_cos_copy),
            patch.object(vp_worker, "_redis_client", fake_redis),
        ):
            hb = asyncio.create_task(heartbeat())
            await asyncio.sleep(0.005)
            res = await flowdoc_tools.doc_attach_file_from_url_handler(
                doc_id="doc-42",
                source_url=_SRC_VIDEO_URL,
                base_url="http://flowdoc.invalid",
                auth_header="Bearer tok",
            )
            stop = True
            await hb

        assert meta_tids and all(tid != loop_tid for tid in meta_tids)
        assert len(cos_tids) == 2 and all(tid != loop_tid for tid in cos_tids)
        assert fake_redis.tids and all(tid != loop_tid for tid in fake_redis.tids)
        assert ticks >= 25, f"event loop stalled; only {ticks} ticks during ~200ms COS+Redis work"
        assert max(intervals) < 45.0, f"max heartbeat interval {max(intervals):.2f}ms indicates blocking"

        assert res["success"] is True
        assert res["mime_type"] == "video/quicktime"
        assert res["size_bytes"] == 4_500_000
        assert res["filename"] == "demo_clip.mov"
        assert "flopsfile:" in res["markdown_card"] and "flopsfile:" in res["markdown_inline"]

        inherited = read_url_preview_sidecar(fake_redis, res["url"])
        assert isinstance(inherited, dict)
        assert inherited["state"] == "ready"
        assert inherited["url"].endswith(".preview.h264.mp4")
        assert inherited["inherited_from_source_url"] == _SRC_VIDEO_URL

    asyncio.run(_run())


def test_doc_attach_image_and_error_contracts_preserved() -> None:
    async def _run() -> None:
        async def fake_get_item(base_url: str, auth_header: str, did: str) -> Dict[str, Any]:
            return {"id": did, "type": "document"}

        def fake_meta(url: str) -> Dict[str, str]:
            return {"filename": "diagram.png", "mime_type": "image/png"}

        def fake_cos_copy(source_key: str, **kwargs: Any) -> Dict[str, Any]:
            return {
                "url": f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/{kwargs['folder_name']}/{kwargs['object_name']}",
                "size_bytes": 12345,
                "mime_type": "image/png",
            }

        # 1. Image attachment uses original upload filename and skips video preview inheritance.
        with (
            patch.object(flowdoc_tools, "get_item", side_effect=fake_get_item),
            patch.object(flowdoc_tools, "get_upload_metadata", side_effect=fake_meta),
            patch.object(flowdoc_tools, "copy_object_to_cos_url", side_effect=fake_cos_copy),
            patch(
                "subsystems.video_preview_system.inherit_or_enqueue_preview_for_copied_video",
                side_effect=AssertionError("must not call video preview for image"),
            ),
        ):
            res = await flowdoc_tools.doc_attach_file_from_url_handler(
                doc_id="doc-1",
                source_url=_SRC_IMAGE_URL,
                base_url="http://flowdoc.invalid",
                auth_header="Bearer tok",
                as_image=True,
                width=640,
            )
        assert res["success"] is True
        assert res["filename"] == "diagram.png"
        assert "flowdoc-image:w=640" in res["markdown"]

        # 2. COS copy failure returns exact error contract without calling preview inheritance.
        with (
            patch.object(flowdoc_tools, "get_item", side_effect=fake_get_item),
            patch.object(flowdoc_tools, "copy_object_to_cos_url", side_effect=RuntimeError("cos down")),
            patch(
                "subsystems.video_preview_system.inherit_or_enqueue_preview_for_copied_video",
                side_effect=AssertionError("must not run after COS copy failure"),
            ),
        ):
            res_err = await flowdoc_tools.doc_attach_file_from_url_handler(
                doc_id="doc-1",
                source_url=_SRC_VIDEO_URL,
                base_url="http://flowdoc.invalid",
                auth_header="Bearer tok",
                filename="clip.mov",
            )
        assert res_err == {"success": False, "error": "COS copy 失败: cos down"}

        # 3. Preview inheritance exception is logged and does NOT fail attachment copy.
        def fake_video_copy(source_key: str, **kwargs: Any) -> Dict[str, Any]:
            return {
                "url": f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/{kwargs['folder_name']}/{kwargs['object_name']}",
                "size_bytes": 999,
                "mime_type": "video/mp4",
            }

        with (
            patch.object(flowdoc_tools, "get_item", side_effect=fake_get_item),
            patch.object(flowdoc_tools, "copy_object_to_cos_url", side_effect=fake_video_copy),
            patch(
                "subsystems.video_preview_system.inherit_or_enqueue_preview_for_copied_video",
                side_effect=RuntimeError("redis sidecar error"),
            ),
        ):
            res_soft = await flowdoc_tools.doc_attach_file_from_url_handler(
                doc_id="doc-1",
                source_url=_SRC_VIDEO_URL,
                base_url="http://flowdoc.invalid",
                auth_header="Bearer tok",
                filename="clip.mp4",
            )
        assert res_soft["success"] is True and res_soft["mime_type"] == "video/mp4"

    asyncio.run(_run())


def test_doc_attach_cancellation_propagates_cleanly_during_cos_and_preview_steps() -> None:
    async def _run() -> None:
        async def fake_get_item(base_url: str, auth_header: str, did: str) -> Dict[str, Any]:
            return {"id": did, "type": "document"}

        # 1. Cancel during COS copy: raises CancelledError promptly, never calls preview inheritance.
        started = threading.Event()
        release = threading.Event()
        preview_called = False

        def blocking_cos_copy(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            started.set()
            release.wait(timeout=2.0)
            return {"url": "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/DOC_ATTACHMENTS/d/x.mp4", "mime_type": "video/mp4"}

        def mark_preview(**kwargs: Any) -> Dict[str, Any]:
            nonlocal preview_called
            preview_called = True
            return {}

        with (
            patch.object(flowdoc_tools, "get_item", side_effect=fake_get_item),
            patch.object(flowdoc_tools, "copy_object_to_cos_url", side_effect=blocking_cos_copy),
            patch("subsystems.video_preview_system.inherit_or_enqueue_preview_for_copied_video", side_effect=mark_preview),
        ):
            task = asyncio.create_task(
                flowdoc_tools.doc_attach_file_from_url_handler(
                    doc_id="doc-1",
                    source_url=_SRC_VIDEO_URL,
                    base_url="http://flowdoc.invalid",
                    auth_header="Bearer tok",
                    filename="clip.mp4",
                )
            )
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

        assert cancel_ms < 100.0
        assert not preview_called

        # 2. Cancel during preview inheritance: CancelledError must NOT be swallowed by except Exception.
        started2 = threading.Event()
        release2 = threading.Event()

        def fast_video_copy(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            return {
                "url": f"https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/{kwargs['folder_name']}/{kwargs['object_name']}",
                "size_bytes": 100,
                "mime_type": "video/mp4",
            }

        def blocking_preview(**kwargs: Any) -> Dict[str, Any]:
            started2.set()
            release2.wait(timeout=2.0)
            return {}

        with (
            patch.object(flowdoc_tools, "get_item", side_effect=fake_get_item),
            patch.object(flowdoc_tools, "copy_object_to_cos_url", side_effect=fast_video_copy),
            patch("subsystems.video_preview_system.inherit_or_enqueue_preview_for_copied_video", side_effect=blocking_preview),
        ):
            task2 = asyncio.create_task(
                flowdoc_tools.doc_attach_file_from_url_handler(
                    doc_id="doc-1",
                    source_url=_SRC_VIDEO_URL,
                    base_url="http://flowdoc.invalid",
                    auth_header="Bearer tok",
                    filename="clip.mp4",
                )
            )
            deadline = time.perf_counter() + 1.0
            while not started2.is_set() and time.perf_counter() < deadline:
                await asyncio.sleep(0.005)
            assert started2.is_set()
            t0 = time.perf_counter()
            task2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task2
            cancel_ms2 = (time.perf_counter() - t0) * 1000.0
            release2.set()

        assert cancel_ms2 < 100.0

    asyncio.run(_run())

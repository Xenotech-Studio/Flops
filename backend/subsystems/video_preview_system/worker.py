"""视频预览镜像异步 worker。

设计：
- 任务粒度：一条 (conv_key, attachment_url)。
- 异步入口 enqueue_preview_job 走模块级 ThreadPoolExecutor；in-process 去重 in-flight 同 (conv_key, url)。
- 同步入口 run_preview_job_sync 给 repair / boot_recover 用，行为相同但当前线程跑完。
- 不依赖 worker 进程；与 server.py 同进程内共享 redis 连接。

数据流：
  pending → 下载源到 tmp → ffprobe codec → 通用兼容(=H.264)? → patch skipped
                                            └→ ffmpeg 转 H.264 → 上传 COS 同目录 .preview.h264.mp4 → patch ready
  任一步异常 → patch failed
  「通用兼容」= 浏览器 + 移动端原生都能播，只有 H.264 满足；VP9 / AV1（浏览器能播但
  iOS AVPlayer 不能）也会转 H.264，保证移动端可播。判据见 codec.needs_transcode。

镜像 key 规则（与用户确认）：
  原 key = CHAT_FILES/{user}/8b37ebcd_2605291038_train_render.mp4
  镜像 key = CHAT_FILES/{user}/8b37ebcd_2605291038_train_render.preview.h264.mp4
  即剥掉最后一段扩展名（若有），追加 .preview.h264.mp4。
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
import urllib.request
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Set, Tuple

from .codec import needs_browser_transcode, needs_transcode, probe_video_codec
from .store_patch import patch_attachment_preview, patch_url_preview_sidecar
from .transcode import transcode_to_h264_mp4


# 当前接受的 COS 顶层目录 —— 想接更多上下文（如 FlowDrive）时往这里加
_ACCEPTED_COS_TOP_PREFIXES = ("CHAT_FILES/", "DOC_ATTACHMENTS/")


logger = logging.getLogger(__name__)


# ──────────────────────────── 模块状态（懒初始化） ────────────────────────────

_executor: Optional[ThreadPoolExecutor] = None
_executor_lock = threading.Lock()

_inflight_keys: Set[Tuple[str, str]] = set()
_inflight_lock = threading.Lock()

_redis_client: Optional[Any] = None  # 调用方通过 set_redis_client 注入


def set_redis_client(rc: Any) -> None:
    """注入 redis 客户端（与 server.py 的 redis_client_user 共用，db=7）。"""
    global _redis_client
    _redis_client = rc


def _get_redis() -> Any:
    """返回注入的 redis 客户端；未注入时回退构造一份本机 db=7。

    回退路径供单元测试 / 离线 repair 脚本用；线上 server.py 会显式注入。
    """
    if _redis_client is not None:
        return _redis_client
    # 兜底（与 server.py 默认一致）
    from redis import Redis
    return Redis(host="localhost", port=6379, db=7, decode_responses=False,
                 socket_connect_timeout=5, socket_timeout=10, retry_on_timeout=True)


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            # 2 个并发足够，转码本身 CPU 重；过高的并发只是排队
            _executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="video-preview")
        return _executor


# ──────────────────────────── COS key / URL ────────────────────────────


def _parse_supported_cos_url(url: str) -> Optional[Tuple[str, str]]:
    """把接受的 COS URL 拆成 (folder_name, basename)。

    接受 host：`<bucket>.cos.<region>.myqcloud.com`，与 flow_upload.cos_upload
    的默认 (flowtask-1302933783 / ap-guangzhou) 对齐。
    接受顶层目录：CHAT_FILES/ 或 DOC_ATTACHMENTS/（_ACCEPTED_COS_TOP_PREFIXES）。
    host 不匹配 / 目录不在白名单 → 返回 None。
    """
    from infra.flow_upload.cos_upload import DEFAULT_BUCKET, DEFAULT_REGION

    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return None
    if u.scheme not in ("https", "http"):
        return None
    expected_host = f"{DEFAULT_BUCKET}.cos.{DEFAULT_REGION}.myqcloud.com"
    if (u.netloc or "").lower() != expected_host:
        return None
    key = (u.path or "").lstrip("/")
    if not key:
        return None
    if not any(key.startswith(p) for p in _ACCEPTED_COS_TOP_PREFIXES):
        return None
    if "/" not in key:
        return None
    folder, basename = key.rsplit("/", 1)
    if not basename:
        return None
    return folder, basename


# 向后兼容：老名字 _parse_chat_files_cos_url 仍可用
_parse_chat_files_cos_url = _parse_supported_cos_url


def _derive_mirror_basename(src_basename: str) -> str:
    """`x.mp4` → `x.preview.h264.mp4`；`x` (无扩展) → `x.preview.h264.mp4`。"""
    if "." in src_basename:
        stem, _ext = src_basename.rsplit(".", 1)
        if not stem:
            stem = src_basename  # 形如 `.hidden` 罕见，保持原样
    else:
        stem = src_basename
    return f"{stem}.preview.h264.mp4"


# ──────────────────────────── 下载源 + 上传镜像 ────────────────────────────


# 下载源是腾讯 COS（国内直连）：显式空 ProxyHandler 强制不走代理，免被进程 proxy env 污染
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _download_to_tmp(url: str, *, timeout_s: float = 120.0) -> Tuple[str, int]:
    """下载源文件到临时路径；返回 (local_path, size_bytes)。失败抛异常。"""
    req = urllib.request.Request(url, method="GET")
    fd, local_path = tempfile.mkstemp(prefix="video_preview_src_", suffix=".bin")
    os.close(fd)
    size = 0
    with _NO_PROXY_OPENER.open(req, timeout=timeout_s) as resp, open(local_path, "wb") as f:
        while True:
            chunk = resp.read(64 * 1024)
            if not chunk:
                break
            f.write(chunk)
            size += len(chunk)
    return local_path, size


def _upload_mirror_to_cos(local_path: str, folder_name: str, mirror_basename: str) -> Tuple[str, int]:
    """上传 H.264 镜像，返回 (mirror_url, size_bytes)。复用 flow_upload.cos_upload.bytes_to_cos_url。"""
    from infra.flow_upload.cos_upload import bytes_to_cos_url

    with open(local_path, "rb") as f:
        body = f.read()
    url = bytes_to_cos_url(
        body,
        folder_name=folder_name,
        object_name=mirror_basename,
        content_type="video/mp4",
    )
    return url, len(body)


# ──────────────────────────── 单条任务（核心） ────────────────────────────


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _patch(conv_key: str, url: str, patch: Dict[str, Any]) -> None:
    """两边都写：conv 内嵌（如果 conv_key 给了）+ URL sidecar（永远写）。

    URL sidecar 是跨上下文（chat / doc / ...）的真源；conv 内嵌只是为了 GET conv 时
    一并返回，避免前端首屏要再发一个请求。conv_key 为空（如 doc 路径）就只写 sidecar。
    """
    rc = _get_redis()
    if conv_key:
        patch_attachment_preview(rc, conv_key, url, patch)
    patch_url_preview_sidecar(rc, url, patch)


def run_preview_job_sync(
    conv_key: str,
    attachment_url: str,
    filename: str = "",
    mime_type: Optional[str] = None,
) -> Dict[str, Any]:
    """同步跑一条预览镜像任务；返回最终写入的 preview dict（含 state）。

    可被 repair 脚本、boot_recover 与 worker 自身复用。任何阶段失败都 patch failed 并返回。
    """
    src_local: Optional[str] = None
    dst_local: Optional[str] = None
    final: Dict[str, Any] = {}
    try:
        # 0. 解析 COS URL → folder + basename
        parsed = _parse_supported_cos_url(attachment_url)
        if not parsed:
            final = {
                "state": "failed",
                "error": "non-CHAT_FILES URL; cannot derive mirror key",
                "updated_at": _now_iso(),
            }
            _patch(conv_key, attachment_url, final)
            return final
        folder_name, src_basename = parsed

        # 1. 下载源到 tmp
        try:
            src_local, _src_size = _download_to_tmp(attachment_url)
        except Exception as e:
            final = {
                "state": "failed",
                "error": f"download failed: {type(e).__name__}: {e}",
                "updated_at": _now_iso(),
            }
            _patch(conv_key, attachment_url, final)
            return final

        # 2. ffprobe codec
        codec, profile = probe_video_codec(src_local)
        if codec is None:
            # 无法探测：标 failed，留下文案给前端
            final = {
                "state": "failed",
                "error": "ffprobe could not identify a video stream",
                "updated_at": _now_iso(),
            }
            _patch(conv_key, attachment_url, final)
            return final

        if not needs_transcode(codec):
            # 只有 H.264 两端通吃 → skip。VP9 / AV1（浏览器能播但移动端原生不能）
            # 不再 skip，落到下面转 H.264，保证移动端也有可播镜像。
            final = {
                "state": "skipped",
                "source_codec": codec,
                "reason": "codec_already_universally_compatible",
                "updated_at": _now_iso(),
            }
            if profile:
                final["source_profile"] = profile
            _patch(conv_key, attachment_url, final)
            return final

        # 3. ffmpeg 转 H.264 mp4
        fd, dst_local = tempfile.mkstemp(prefix="video_preview_dst_", suffix=".mp4")
        os.close(fd)
        err = transcode_to_h264_mp4(src_local, dst_local)
        if err is not None:
            final = {
                "state": "failed",
                "source_codec": codec,
                "error": err,
                "updated_at": _now_iso(),
            }
            if profile:
                final["source_profile"] = profile
            _patch(conv_key, attachment_url, final)
            return final

        # 4. 上传镜像到 COS 同目录
        mirror_basename = _derive_mirror_basename(src_basename)
        try:
            mirror_url, mirror_size = _upload_mirror_to_cos(dst_local, folder_name, mirror_basename)
        except Exception as e:
            final = {
                "state": "failed",
                "source_codec": codec,
                "error": f"COS upload failed: {type(e).__name__}: {e}",
                "updated_at": _now_iso(),
            }
            if profile:
                final["source_profile"] = profile
            _patch(conv_key, attachment_url, final)
            return final

        final = {
            "state": "ready",
            "url": mirror_url,
            "kind": "h264_mp4",
            "source_codec": codec,
            "size_bytes": mirror_size,
            "reason": (
                "browser_incompatible_codec"
                if needs_browser_transcode(codec)
                else "native_incompatible_codec"
            ),
            "updated_at": _now_iso(),
        }
        if profile:
            final["source_profile"] = profile
        _patch(conv_key, attachment_url, final)
        return final
    finally:
        for p in (src_local, dst_local):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


# ──────────────────────────── 异步入口 ────────────────────────────


def _job_key(conv_key: str, attachment_url: str) -> Tuple[str, str]:
    return (conv_key, attachment_url)


def _run_job_async(conv_key: str, attachment_url: str, filename: str, mime_type: Optional[str]) -> None:
    try:
        run_preview_job_sync(conv_key, attachment_url, filename, mime_type)
    except Exception:
        logger.exception("video_preview job crashed: %s %s", conv_key, attachment_url)
    finally:
        with _inflight_lock:
            _inflight_keys.discard(_job_key(conv_key, attachment_url))


def enqueue_preview_job(
    conv_key: str,
    attachment_url: str,
    filename: str = "",
    mime_type: Optional[str] = None,
) -> bool:
    """把一条任务丢到后台线程池跑。返回 True 表示入队成功，False 表示已在飞行。

    调用方应已经把 attachment.preview = {state: pending} 写入 conversation dict（chat 场景），
    或调用方负责事先把 sidecar 占位 pending（doc 场景）。conv_key 可为空（doc 场景）。
    """
    if not attachment_url:
        return False
    k = _job_key(conv_key or "", attachment_url)
    with _inflight_lock:
        if k in _inflight_keys:
            return False
        _inflight_keys.add(k)
    try:
        ex = _get_executor()
        ex.submit(_run_job_async, conv_key, attachment_url, filename, mime_type)
        return True
    except Exception:
        with _inflight_lock:
            _inflight_keys.discard(k)
        logger.exception("enqueue_preview_job submit failed: %s %s", conv_key, attachment_url)
        return False

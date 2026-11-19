"""doc_attach_file_from_url 把聊天附件复制到 DOC_ATTACHMENTS/ 后，预览镜像怎么落？

两条路：
1. **继承**：源 URL 已经有 ready 镜像（绝大多数 chat 视频经过 worker 后都会有），
   COS 服务端 copy 那份镜像到目的 doc 路径的镜像 key，写 URL sidecar 为 ready。
   这条路不用下载 / 不用 ffmpeg，几毫秒搞定。
2. **回落 enqueue**：源 URL 没 sidecar 或不是 ready（譬如还在 pending / failed），
   走正常的后台 worker 流程：把目的 URL 标 pending，丢线程池让 ffmpeg 转。

两条路都用 video_preview.store_patch 写 URL sidecar，这样 doc 预览 modal 通过
GET /api/preview/by-url 读到的就是最终状态。

不在这里碰 conv 内嵌字段——doc 不在 conv 上下文里。
"""

from __future__ import annotations

import logging
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, cast

from .store_patch import (
    patch_url_preview_sidecar,
    read_url_preview_sidecar,
)
from .worker import (
    _derive_mirror_basename,  # pyright: ignore[reportPrivateUsage] —— 同包内部共用
    _parse_supported_cos_url,  # pyright: ignore[reportPrivateUsage]
    enqueue_preview_job,
)


logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cos_key_from_url(url: str) -> Optional[str]:
    """https://<bucket>.cos.<region>.myqcloud.com/<key> → <key>"""
    try:
        u = urllib.parse.urlparse(url or "")
    except ValueError:
        return None
    if u.scheme not in ("https", "http"):
        return None
    path = (u.path or "").lstrip("/")
    return path or None


def inherit_or_enqueue_preview_for_copied_video(
    r: Any = None,
    *,
    source_url: str,
    new_url: str,
    new_filename: str = "",
    mime_type: Optional[str] = None,
) -> Dict[str, Any]:
    """source_url 是聊天附件，new_url 是它在 DOC_ATTACHMENTS 下的拷贝。

    返回写入 sidecar 的最终 preview dict。r=None 时走 worker._get_redis 兜底。
    """
    mt = (mime_type or "").lower()
    if not mt.startswith("video/"):
        return {}
    if not source_url or not new_url:
        return {}
    if r is None:
        from .worker import _get_redis as _wr_get_redis  # pyright: ignore[reportPrivateUsage] —— 避免循环导入：函数内 import
        r = _wr_get_redis()

    # 解析目标 URL：必须是我们认可的 COS 路径
    parsed_new = _parse_supported_cos_url(new_url)
    if not parsed_new:
        return {}
    new_folder, new_basename = parsed_new

    # 看源 URL 在 sidecar 里的状态
    src_preview = read_url_preview_sidecar(r, source_url)

    # 快路径：源有 ready 镜像 → COS-copy 那份镜像到 doc 路径
    if isinstance(src_preview, dict) and src_preview.get("state") == "ready":
        src_mirror_url = str(src_preview.get("url") or "")
        src_mirror_key = _cos_key_from_url(src_mirror_url) if src_mirror_url else None
        if src_mirror_key:
            try:
                from infra.flow_upload.cos_upload import DEFAULT_BUCKET, copy_object_to_cos_url  # pyright: ignore[reportUnknownVariableType] —— copy_object_to_cos_url 返回裸 dict（外部子模块签名）

                _copy_object_to_cos_url = cast(
                    "Callable[..., Dict[str, Any]]", copy_object_to_cos_url  # pyright: ignore[reportUnknownArgumentType] —— 外部子模块，返回类型未标注
                )
                cp = _copy_object_to_cos_url(
                    src_mirror_key,
                    folder_name=new_folder,
                    object_name=_derive_mirror_basename(new_basename),
                    bucket=DEFAULT_BUCKET,
                )
                inherited = {
                    "state": "ready",
                    "url": str(cp.get("url") or ""),
                    "kind": src_preview.get("kind", "h264_mp4"),
                    "source_codec": src_preview.get("source_codec"),
                    "size_bytes": cp.get("size_bytes"),
                    "reason": "browser_incompatible_codec",
                    "updated_at": _now_iso(),
                    "inherited_from_source_url": source_url,
                }
                src_profile = src_preview.get("source_profile")
                if src_profile:
                    inherited["source_profile"] = src_profile
                patch_url_preview_sidecar(r, new_url, inherited)
                return inherited
            except Exception:
                logger.exception(
                    "preview mirror COS copy failed; falling back to full transcode: %s -> %s",
                    source_url, new_url,
                )
                # 走下面 enqueue 兜底

    # 源是 skipped（H.264 之类浏览器友好编码）：doc 拷贝也是 skipped，省一次 ffprobe
    if isinstance(src_preview, dict) and src_preview.get("state") == "skipped":
        carry = {
            "state": "skipped",
            "source_codec": src_preview.get("source_codec"),
            "reason": "codec_already_browser_compatible",
            "updated_at": _now_iso(),
            "inherited_from_source_url": source_url,
        }
        src_profile = src_preview.get("source_profile")
        if src_profile:
            carry["source_profile"] = src_profile
        patch_url_preview_sidecar(r, new_url, carry)
        return carry

    # 慢路径：没现成镜像（源未处理 / pending / failed）→ 标 pending 入队
    pending = {"state": "pending", "updated_at": _now_iso()}
    patch_url_preview_sidecar(r, new_url, pending)
    enqueue_preview_job("", new_url, filename=new_filename, mime_type=mt)
    return pending

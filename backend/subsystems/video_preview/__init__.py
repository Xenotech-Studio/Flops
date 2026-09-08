"""视频附件浏览器预览镜像。

附件落地后异步探测 codec；非浏览器友好编码（mpeg4 / mjpeg / hevc / prores 等）
旁路生成 H.264 镜像（不动原文件），前端预览器优先放镜像，下载仍是源文件。

公开入口：
- enqueue_preview_job(conv_key, attachment_url, filename, mime_type)
- run_preview_job_sync(conv_key, attachment_url, filename, mime_type) -> dict
- read_preview_state(conv_key, attachment_url) -> Optional[dict]
- recover_pending_on_boot(...)（启动时调）
"""

from .worker import enqueue_preview_job, run_preview_job_sync
from .store_patch import (
    read_preview_state,
    read_url_preview_sidecar,
    patch_url_preview_sidecar,
    url_sidecar_key,
)
from .boot_recover import recover_pending_on_boot
from .doc_inherit import inherit_or_enqueue_preview_for_copied_video

__all__ = [
    "enqueue_preview_job",
    "run_preview_job_sync",
    "read_preview_state",
    "read_url_preview_sidecar",
    "patch_url_preview_sidecar",
    "url_sidecar_key",
    "recover_pending_on_boot",
    "inherit_or_enqueue_preview_for_copied_video",
]

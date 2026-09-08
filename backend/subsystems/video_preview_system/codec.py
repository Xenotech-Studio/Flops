"""ffprobe 探测视频 codec + 浏览器友好编码白名单。"""

from __future__ import annotations

import json
import subprocess
from typing import Any, Dict, List, Optional, Tuple, cast

# Chrome / Firefox / Safari / Edge 都原生解的视频编码。HEVC 在 Safari 行，
# 但 Chrome / Firefox 默认不解，所以不放进白名单，强制转 H.264。
BROWSER_OK_VIDEO_CODECS = frozenset({"h264", "vp8", "vp9", "av1"})

# 移动端原生播放器（iOS AVPlayer / Android ExoPlayer）能解的视频编码。
# AVPlayer 只解 H.264 / HEVC，**不解 VP8 / VP9 / AV1**（也不认 WebM 容器）——
# 这恰是浏览器白名单覆盖、原生不覆盖的缺口。两边白名单的交集 = {h264}，
# 即只有 H.264 是浏览器 + 原生都能播的通用编码。
NATIVE_OK_VIDEO_CODECS = frozenset({"h264", "hevc"})


def probe_video_codec(local_path: str, *, timeout_s: float = 15.0) -> Tuple[Optional[str], Optional[str]]:
    """返回 (codec_name, profile)；探测失败时 codec_name=None。

    codec_name 是 ffprobe 给的 short name，例如 'h264' / 'mpeg4' / 'hevc' / 'mjpeg' / 'av1'。
    profile 是 'Simple Profile' / 'High' 之类，可为 None。
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,profile",
        "-of", "json",
        local_path,
    ]
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_s, check=False
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None, None
    if out.returncode != 0:
        return None, None
    try:
        data = json.loads(out.stdout or "{}")
    except json.JSONDecodeError:
        return None, None
    streams = cast(List[Any], data.get("streams") or [])
    if not streams or not isinstance(streams[0], dict):
        return None, None
    s = cast(Dict[str, Any], streams[0])
    codec = s.get("codec_name")
    profile = s.get("profile")
    return (str(codec) if codec else None), (str(profile) if profile else None)


def needs_browser_transcode(codec_name: Optional[str]) -> bool:
    """codec 不在浏览器白名单 → 浏览器需要 H.264 镜像。None（探测失败）保守返回 True。"""
    if not codec_name:
        return True
    return codec_name.lower() not in BROWSER_OK_VIDEO_CODECS


def needs_native_transcode(codec_name: Optional[str]) -> bool:
    """codec 不在原生白名单 → 移动端原生播放器需要 H.264 镜像（如 VP9 / AV1）。
    None（探测失败）保守返回 True。"""
    if not codec_name:
        return True
    return codec_name.lower() not in NATIVE_OK_VIDEO_CODECS


def needs_transcode(codec_name: Optional[str]) -> bool:
    """浏览器或移动端原生任一播不了 → 需要 H.264 镜像。
    等价于 codec != h264（h264 是唯一两端都能播的通用编码）。
    这是 worker 决定转码/skip 的统一判据，确保 VP9 / AV1 等"浏览器能播但原生不能"
    的视频也会生成一份移动端可播的 H.264 镜像。"""
    return needs_browser_transcode(codec_name) or needs_native_transcode(codec_name)

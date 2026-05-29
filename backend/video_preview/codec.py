"""ffprobe 探测视频 codec + 浏览器友好编码白名单。"""

from __future__ import annotations

import json
import subprocess
from typing import Optional, Tuple

# Chrome / Firefox / Safari / Edge 都原生解的视频编码。HEVC 在 Safari 行，
# 但 Chrome / Firefox 默认不解，所以不放进白名单，强制转 H.264。
BROWSER_OK_VIDEO_CODECS = frozenset({"h264", "vp8", "vp9", "av1"})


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
    streams = data.get("streams") or []
    if not streams or not isinstance(streams[0], dict):
        return None, None
    s = streams[0]
    codec = s.get("codec_name")
    profile = s.get("profile")
    return (str(codec) if codec else None), (str(profile) if profile else None)


def needs_browser_transcode(codec_name: Optional[str]) -> bool:
    """codec 不在白名单 → 需要转 H.264 镜像。None（探测失败）保守返回 True。"""
    if not codec_name:
        return True
    return codec_name.lower() not in BROWSER_OK_VIDEO_CODECS

"""ffmpeg 把任意视频转 H.264 mp4 用于浏览器 <video> 预览。"""

from __future__ import annotations

import subprocess
from typing import Optional


def transcode_to_h264_mp4(
    src_path: str,
    dst_path: str,
    *,
    timeout_s: float = 600.0,
    crf: int = 23,
    preset: str = "veryfast",
) -> Optional[str]:
    """返回错误字符串；None 表示成功。

    - libx264 / yuv420p：跨浏览器最稳。CRF 23 + veryfast 是质量/速度折中。
    - 音轨：用 `-c:a aac -b:a 128k`，源无音轨 ffmpeg 自动跳过。
    - `+faststart`：moov 移到文件头，浏览器边下边播。
    - `-pix_fmt yuv420p`：4:2:0 chroma，所有浏览器都能硬解 / 软解。
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-i", src_path,
        "-c:v", "libx264",
        "-preset", preset,
        "-crf", str(int(crf)),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
        # 偶数宽高，否则 libx264 在某些场景拒绝
        "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        dst_path,
    ]
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_s, check=False
        )
    except subprocess.TimeoutExpired:
        return f"ffmpeg timeout after {timeout_s}s"
    except (FileNotFoundError, OSError) as e:
        return f"ffmpeg launch failed: {e}"
    if out.returncode != 0:
        # 末尾 1000 字符通常足够定位 codec/filter 错误
        tail = (out.stderr or "")[-1000:]
        return f"ffmpeg exit={out.returncode}: {tail}"
    return None

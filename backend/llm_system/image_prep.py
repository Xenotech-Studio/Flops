"""图片 URL → base64 data URI 转换。

Kimi K3 视觉 API 只接受 base64 data URI，拒绝 HTTPS 直链（实测 `unsupported
image url`）。本模块把 COS 直链下载→(超阈值)等比缩放→base64 编码成 data URI，
供 wire_prep 在发往 kimicode/* 模型前就地替换 image_url。

下载走 httpx.Client(trust_env=False)：**硬要求**——进程内 Clash proxy env 会把
本机/COS 直链请求打成 502（见 [[project_sibling_integrations_local]] 同款坑）。

LRU 缓存 (url, max_long_edge, jpeg_quality)：COS 直链不可变，多轮重复传同一图
不必反复下载+编码。
"""
from __future__ import annotations

import base64
import io
import logging
from functools import lru_cache
from typing import Any, Dict

import httpx
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

# 缩放后编码体积兜底：Kimi/多数视觉 API 对单图有硬上限，超阈值再降质。
_MAX_ENCODED_BYTES = 5 * 1024 * 1024
_DOWNLOAD_TIMEOUT = 30.0
# 下载体积兜底：避免误传超大文件把内存打爆（COS 图片正常 < 20MB）。
_MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024


def _has_alpha(img: "Image.Image") -> bool:
    """截图/图表常带透明通道，保 PNG 无损；否则走 JPEG 有损省体积。"""
    if img.mode in ("RGBA", "LA"):
        return True
    if img.mode == "P" and "transparency" in img.info:  # pyright: ignore[reportUnknownMemberType]
        return True
    return False


def _encode_image(img: "Image.Image", jpeg_quality: int) -> "tuple[bytes, str]":
    """把 PIL Image 编码成 (bytes, mime)。有 alpha 走 PNG，否则 JPEG q=jpeg_quality。"""
    buf = io.BytesIO()
    if _has_alpha(img):
        rgba = img if img.mode == "RGBA" else img.convert("RGBA")
        rgba.save(buf, format="PNG", optimize=True)
        mime = "image/png"
    else:
        rgb = img if img.mode == "RGB" else img.convert("RGB")
        rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        mime = "image/jpeg"
    return buf.getvalue(), mime


def _encode_data_uri(img: "Image.Image", jpeg_quality: int) -> "tuple[str, int]":
    """把 PIL Image 编码成 (data_uri, 原始字节数)。有 alpha 走 PNG，否则 JPEG q=jpeg_quality。"""
    raw, mime = _encode_image(img, jpeg_quality)
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}", len(raw)


def _flatten_to_white(img: "Image.Image") -> "Image.Image":
    """有 alpha 的图铺白底 flatten 成 RGB，供「PNG 无 quality 概念」时降质兜底用。"""
    flat = Image.new("RGB", img.size, (255, 255, 255))
    src = img if img.mode == "RGBA" else img.convert("RGBA")
    flat.paste(src, mask=src.split()[-1])
    return flat


@lru_cache(maxsize=256)
def image_url_to_base64_data_uri(
    image_url: str, max_long_edge: int = 1568, jpeg_quality: int = 85
) -> str:
    """下载 image_url，超 max_long_edge 等比缩放，编码为 base64 data URI 返回。

    - 最长边 > max_long_edge 时等比缩小（Image.thumbnail，only-shrink，小图不动）；
    - 有 alpha 通道保 PNG（截图/图表保真），否则 JPEG q=jpeg_quality；
    - 编码后仍 > 5MB 则降到 q50 重编码（JPEG，PNG 亦 flatten 兜底）;
    - 结果按 (url, max_long_edge, jpeg_quality) LRU 缓存（COS 直链不变）。

    失败抛异常（httpx / PIL 原生异常），由上层 catch 后回退原 URL——**不崩整个请求**。
    """
    u = (image_url or "").strip()
    if not u:
        raise ValueError("image_url is empty")

    with httpx.Client(trust_env=False, timeout=_DOWNLOAD_TIMEOUT, follow_redirects=True) as client:
        resp = client.get(u)
        resp.raise_for_status()
        data = resp.content
    if len(data) > _MAX_DOWNLOAD_BYTES:
        raise ValueError(f"image too large to fetch: {len(data)} bytes")

    img = Image.open(io.BytesIO(data))
    # EXIF 方向归一，避免手机竖拍图被横过来喂给模型。exif_transpose 仅在 in_place=True 时
    # 才返回 None（此处未传，恒返回新 Image）。
    img = ImageOps.exif_transpose(img)
    assert img is not None
    # thumbnail 天然 only-shrink：小图 no-op，大图等比缩到框内。
    if max_long_edge and (img.width > max_long_edge or img.height > max_long_edge):
        img.thumbnail((max_long_edge, max_long_edge), Image.Resampling.LANCZOS)

    uri, nbytes = _encode_data_uri(img, jpeg_quality)
    if nbytes > _MAX_ENCODED_BYTES:
        # 体积兜底：降质 q50 重编码。有 alpha 的 PNG 无 quality 概念，flatten 到白底走 JPEG。
        if _has_alpha(img):
            uri, nbytes = _encode_data_uri(_flatten_to_white(img), 50)
        else:
            uri, nbytes = _encode_data_uri(img, 50)
        logger.info("[image_prep] 体积兜底降质 q50: %s → %d bytes", u[:120], nbytes)
    return uri


def downscale_image_bytes(
    data: bytes, *, max_long_edge: int = 1568, jpeg_quality: int = 85
) -> Dict[str, Any]:
    """原始图片字节 → 适合送视觉通道的字节。与 image_url_to_base64_data_uri 同口径。

    - EXIF 方向归一（手机竖拍图不被横过来喂模型）；
    - 最长边 > max_long_edge 时 LANCZOS 等比缩小（thumbnail 天然 only-shrink，小图不动）；
    - 有 alpha 保 PNG，否则 JPEG q=jpeg_quality；编码后 > 5MB 降 q50 重编码（PNG flatten 白底）。

    返回 {"body", "mime_type", "width", "height", "original_width", "original_height", "resized"}。
    失败抛 PIL 原生异常，由上层 catch。
    """
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    assert img is not None
    ow, oh = img.width, img.height
    if max_long_edge and (ow > max_long_edge or oh > max_long_edge):
        img.thumbnail((max_long_edge, max_long_edge), Image.Resampling.LANCZOS)

    raw, mime = _encode_image(img, jpeg_quality)
    if len(raw) > _MAX_ENCODED_BYTES:
        raw, mime = _encode_image(_flatten_to_white(img) if _has_alpha(img) else img, 50)
        logger.info("[image_prep] 体积兜底降质 q50: %d bytes", len(raw))
    return {
        "body": raw,
        "mime_type": mime,
        "width": img.width,
        "height": img.height,
        "original_width": ow,
        "original_height": oh,
        "resized": bool(img.width != ow or img.height != oh),
    }


__all__ = ["image_url_to_base64_data_uri", "downscale_image_bytes"]

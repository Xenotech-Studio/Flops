"""聊天上传对象的原始文件信息；不设置 TTL，生命周期与聊天上传对象一致。"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Dict, cast
from urllib.parse import unquote, urlsplit

from infra import redis_clients

logger = logging.getLogger(__name__)


def _key(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("upload URL must be HTTP(S)")
    # 签名参数/fragment 不改变对象身份；保留 bucket host 和完整对象路径。
    identity = f"{parsed.netloc.lower()}{unquote(parsed.path)}"
    return "flops:upload_metadata:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def save_upload_metadata(url: str, filename: str, mime_type: str) -> None:
    """只在 COS 上传成功后调用；写入失败不能向客户端报告完整上传成功。"""
    client = redis_clients.redis_client_user
    if client is None:
        raise RuntimeError("upload metadata store unavailable")
    row = {"filename": filename, "mime_type": mime_type}
    if not client.set(_key(url), json.dumps(row, ensure_ascii=False)):
        raise RuntimeError("upload metadata write failed")


def get_upload_metadata(url: str) -> Dict[str, str]:
    """未登记的外部 URL、旧对象或 Redis 不可用时保留调用方的兼容回退。"""
    client = redis_clients.redis_client_user
    if client is None:
        return {}
    try:
        raw = client.get(_key(url))
        if not isinstance(raw, (str, bytes)):
            return {}
        value: object = json.loads(raw)
        if not isinstance(value, dict):
            return {}
        row = cast(Dict[str, object], value)
        return {k: v for k in ("filename", "mime_type")
                if isinstance((v := row.get(k)), str) and v}
    except Exception:
        logger.warning("Cannot read upload metadata", exc_info=True)
        return {}

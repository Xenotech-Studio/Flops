"""GitHub 集成凭证仓库 —— **独立于** ``llm_system.user_provider_keys``（LLM BYOK）。

隔离要素（用户明确要求：权限凭证不与别的特性混用）：
- 模块：本文件（不碰 user_provider_keys）。
- Redis key：``flops:github:cred:{user_id}``（Flops 自有命名空间，非 LLM key 命名空间），
  存进 ``redis_clients.redis_client_user``（db=7 用户池，与 BYOK 同 redis 句柄但 key 前缀独立）。
- 存储形态：token 本体 **AES-256-GCM 密文**落库（BYOK 是明文），信封 JSON 里只有密文 +
  非敏感元数据（login / scopes / 末4位 hint / kind / 时间戳）。
- 加密主密钥：经 HKDF-SHA256 从进程内 ``transport.priv`` 派生（专用 label 做域隔离）。
  选它而非会话级 K_conv：GitHub token 是**账户级委托凭证**，须在后台 / 自主 run（无 K_conv）
  中可用，故用服务端可解的主密钥——这是有意取舍（与 claudecode 后端 Fernet 存储同构）。
  ``steven.key`` 永不进生产进程，故不能用它。
- AAD 绑定 user_id：跨用户搬运密文 → GCM tag 校验失败（多租户隔离加固）。

**加解密收口在 ``_encrypt_token`` / ``_decrypt_token`` 两处**，换密钥 / 换算法只改这里，
对外 get/set/delete/status 接口不变。

对外**绝不回传明文 token**：``get_status`` 只给 configured + 末4位 hint + login/scopes。
明文只经 ``get_credential`` 返回给服务端调用方（access/refresh 包成 ``RedactedToken``，
刷新逻辑见 tools.github.client.ensure_valid_token）。

纯 OAuth 存储：写入只走 ``set_oauth_credentials`` / ``update_access_token``。
**兼容读旧 PAT 信封**：历史手动 PAT 存的 ``kind='pat'`` 信封仍能被 ``get_credential`` /
``get_status`` 正常读出（``ensure_valid_token`` 对非 OAuth 直接放行、不刷新）。
"""
from __future__ import annotations

import base64
import json
import time
from functools import lru_cache
from typing import Any, Dict, List, Optional, cast

from infra.transport_key import ensure_transport_private_key_path
from infra import redis_clients
from flops_agent.crypto import aes_gcm_decrypt, aes_gcm_encrypt
from flops_agent.crypto import transport

ensure_transport_private_key_path()

from .redact import RedactedToken

# 密文信封版本（未来换算法 / 轮换主密钥时 +1，解密按版本分派）
_ENVELOPE_VERSION = 1

# HKDF 域隔离 label —— 与 transport 的其它用途（解 K_conv）互不影响，即便同源私钥。
_HKDF_INFO = b"flops-github-cred-aes-key-v1"


def _redis():
    return redis_clients.redis_client_user


def _key(user_id: str) -> str:
    return f"flops:github:cred:{user_id}"


# ── 主密钥派生（收口点之一）───────────────────────────────────────────────
@lru_cache(maxsize=1)
def _master_key() -> bytes:
    """从进程内 transport 私钥 HKDF 出 32 字节 AES 主密钥（专用 label，缓存）。"""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    priv = transport._load_private_key()  # noqa: SLF001（同库内部；transport 无公开 bytes 访问器） # pyright: ignore[reportPrivateUsage]
    der = priv.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO
    ).derive(der)


# ── token 加解密（唯一收口）─────────────────────────────────────────────
def _encrypt_token(user_id: str, token: str) -> str:
    """token 明文 → base64(密文)。aad 绑定 user_id。"""
    blob = aes_gcm_encrypt(
        token.encode("utf-8"), _master_key(), aad=user_id.encode("utf-8")
    )
    return base64.b64encode(blob).decode("ascii")


def _decrypt_token(user_id: str, ct_b64: str) -> Optional[str]:
    """base64(密文) → token 明文；失败（篡改 / 换密钥 / 跨用户搬运）返回 None。"""
    try:
        blob = base64.b64decode(ct_b64)
        pt = aes_gcm_decrypt(blob, _master_key(), aad=user_id.encode("utf-8"))
        return pt.decode("utf-8")
    except Exception:
        return None


# ── 信封读写 ────────────────────────────────────────────────────────────
def _load_envelope(user_id: str) -> Optional[Dict[str, Any]]:
    uid = (user_id or "").strip()
    if not uid:
        return None
    r = _redis()
    if r is None:
        return None
    raw = r.get(_key(uid))
    if not raw:
        return None
    try:
        data: Any = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return cast(Dict[str, Any], data)


def _mask(token: str) -> str:
    s = (token or "").strip()
    return ("••••" + s[-4:]) if len(s) > 4 else "••••"


# ── 对外 API（纯 OAuth 写入）──────────────────────────────────────────────
def set_oauth_credentials(
    user_id: str,
    *,
    access_token: str,
    refresh_token: Optional[str] = None,
    expires_in: Optional[int] = None,
    login: Optional[str] = None,
    scopes: Optional[List[str]] = None,
) -> None:
    """OAuth 授权成功后写入凭证（access + 可选 refresh 均加密；expires_at 明文）。

    与 PAT 共用同一 Redis key / 信封结构：``kind='oauth'``、access 存 ``ct``、
    refresh 存 ``ct_refresh``、``expires_at`` = now + expires_in（无 expires_in → None，
    表示非过期 token）。覆盖既有 PAT/OAuth 凭证。
    """
    uid = (user_id or "").strip()
    if not uid or not (access_token or "").strip():
        return
    r = _redis()
    if r is None:
        return
    now = int(time.time())
    prev = _load_envelope(uid) or {}
    refresh_stripped = (refresh_token or "").strip()
    envelope = {
        "v": _ENVELOPE_VERSION,
        "kind": "oauth",
        "ct": _encrypt_token(uid, access_token.strip()),
        "ct_refresh": _encrypt_token(uid, refresh_stripped) if refresh_stripped else None,
        "expires_at": (now + int(expires_in)) if expires_in else None,
        "login": (login or prev.get("login") or None),
        "scopes": scopes if isinstance(scopes, list) else prev.get("scopes"),
        "hint": _mask(access_token),
        "created_at": prev.get("created_at") or now,
        "updated_at": now,
    }
    r.set(_key(uid), json.dumps(envelope, ensure_ascii=False).encode("utf-8"))


def get_credential(user_id: str) -> Optional[Dict[str, Any]]:
    """返回完整凭证（含解密后的 access / refresh，包成 RedactedToken）供刷新逻辑用。

    ``{"kind", "access": RedactedToken, "refresh": RedactedToken|None,
       "expires_at": int|None, "login", "scopes"}``；未配置 / 解密失败 → None。
    """
    env = _load_envelope(user_id)
    if not env or not env.get("ct"):
        return None
    uid = (user_id or "").strip()
    access = _decrypt_token(uid, env["ct"])
    if not access:
        return None
    refresh = None
    if env.get("ct_refresh"):
        refresh = _decrypt_token(uid, env["ct_refresh"])
    return {
        "kind": env.get("kind") or "pat",
        "access": RedactedToken(access),
        "refresh": RedactedToken(refresh) if refresh else None,
        "expires_at": env.get("expires_at"),
        "login": env.get("login"),
        "scopes": env.get("scopes"),
    }


def update_access_token(
    user_id: str,
    *,
    access_token: str,
    expires_in: Optional[int] = None,
    refresh_token: Optional[str] = None,
) -> None:
    """刷新后回写新的 access token（+ 可选轮换的 refresh + 新 expires_at），不动 login/scopes/created_at。"""
    uid = (user_id or "").strip()
    if not uid or not (access_token or "").strip():
        return
    env = _load_envelope(uid)
    if not env:
        return
    r = _redis()
    if r is None:
        return
    now = int(time.time())
    env["ct"] = _encrypt_token(uid, access_token.strip())
    env["hint"] = _mask(access_token)
    if expires_in is not None:
        env["expires_at"] = now + int(expires_in)
    refresh_stripped = (refresh_token or "").strip()
    if refresh_stripped:
        env["ct_refresh"] = _encrypt_token(uid, refresh_stripped)
    env["updated_at"] = now
    r.set(_key(uid), json.dumps(env, ensure_ascii=False).encode("utf-8"))


def delete_token(user_id: str) -> None:
    uid = (user_id or "").strip()
    if not uid:
        return
    r = _redis()
    if r is not None:
        r.delete(_key(uid))


def get_status(user_id: str) -> Dict[str, Any]:
    """对外（前端）安全形态：不含明文 token。

    ``{"configured": bool, "hint": "••••abcd", "login": str|None,
       "scopes": [...]|None, "kind": str, "updated_at": int}``
    """
    env = _load_envelope(user_id)
    if not env or not env.get("ct"):
        return {"configured": False}
    return {
        "configured": True,
        "hint": env.get("hint") or "••••",
        "login": env.get("login"),
        "scopes": env.get("scopes"),
        "kind": env.get("kind") or "pat",
        "updated_at": env.get("updated_at"),
    }


__all__ = [
    "set_oauth_credentials",
    "get_credential",
    "update_access_token",
    "delete_token",
    "get_status",
]

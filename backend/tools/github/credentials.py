"""GitHub 集成凭证仓库 —— **独立于** ``llm_system.user_provider_keys``（LLM BYOK）。

隔离要素（用户明确要求：权限凭证不与别的特性混用）：
- 模块：本文件（不碰 user_provider_keys）。
- Redis key：``flops:github:cred:{user_id}``（Flops 自有命名空间，非 LLM key 命名空间），
  存进 ``app_state.redis_client_user``（db=7 用户池，与 BYOK 同 redis 句柄但 key 前缀独立）。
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
明文只经 ``get_token`` 返回给服务端调用方（构造 Authorization 头），且包成 ``RedactedToken``。
"""
from __future__ import annotations

import base64
import json
import time
from functools import lru_cache
from typing import Any, Dict, List, Optional

import app_state
from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt

from .redact import RedactedToken

# 密文信封版本（未来换算法 / 轮换主密钥时 +1，解密按版本分派）
_ENVELOPE_VERSION = 1

# HKDF 域隔离 label —— 与 transport 的其它用途（解 K_conv）互不影响，即便同源私钥。
_HKDF_INFO = b"flops-github-cred-aes-key-v1"


def _redis():
    return app_state.redis_client_user


def _key(user_id: str) -> str:
    return f"flops:github:cred:{user_id}"


# ── 主密钥派生（收口点之一）───────────────────────────────────────────────
@lru_cache(maxsize=1)
def _master_key() -> bytes:
    """从进程内 transport 私钥 HKDF 出 32 字节 AES 主密钥（专用 label，缓存）。"""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    from flops_agent.crypto import transport

    priv = transport._load_private_key()  # noqa: SLF001（同库内部；transport 无公开 bytes 访问器）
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
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _mask(token: str) -> str:
    s = (token or "").strip()
    return ("••••" + s[-4:]) if len(s) > 4 else "••••"


# ── 对外 API ────────────────────────────────────────────────────────────
def set_token(
    user_id: str,
    token: str,
    *,
    kind: str = "pat",
    login: Optional[str] = None,
    scopes: Optional[List[str]] = None,
) -> None:
    """写入 / 覆盖某用户的 GitHub token（密文落库）。token 为空串 = 删除。

    login / scopes 为**非敏感**元数据（配置校验时从 GitHub 探得），供 status 展示；
    可为空（延迟到下次 test 时补齐）。
    """
    uid = (user_id or "").strip()
    if not uid:
        return
    r = _redis()
    if r is None:
        return
    val = (token or "").strip()
    if not val:
        r.delete(_key(uid))
        return
    now = int(time.time())
    prev = _load_envelope(uid) or {}
    envelope = {
        "v": _ENVELOPE_VERSION,
        "ct": _encrypt_token(uid, val),
        "kind": (kind or "pat").strip() or "pat",
        "login": (login or prev.get("login") or None),
        "scopes": scopes if isinstance(scopes, list) else prev.get("scopes"),
        "hint": _mask(val),
        "created_at": prev.get("created_at") or now,
        "updated_at": now,
    }
    r.set(_key(uid), json.dumps(envelope, ensure_ascii=False).encode("utf-8"))


def get_token(user_id: str) -> Optional[RedactedToken]:
    """返回该用户的 GitHub token（包成 RedactedToken，仅供服务端构造请求头）。

    严格 per-user：调用方须传**已鉴权**的 user_id（来自 ToolContext / Depends）。
    未配置 / 解密失败 → None。
    """
    env = _load_envelope(user_id)
    if not env:
        return None
    ct = env.get("ct")
    if not isinstance(ct, str) or not ct:
        return None
    plain = _decrypt_token((user_id or "").strip(), ct)
    if not plain:
        return None
    return RedactedToken(plain)


def delete_token(user_id: str) -> None:
    uid = (user_id or "").strip()
    if not uid:
        return
    r = _redis()
    if r is not None:
        r.delete(_key(uid))


def has_token(user_id: str) -> bool:
    env = _load_envelope(user_id)
    return bool(env and env.get("ct"))


def update_verification_meta(
    user_id: str, *, login: Optional[str], scopes: Optional[List[str]]
) -> None:
    """test 通过后回填 login / scopes（不动密文，不改 created_at）。"""
    env = _load_envelope(user_id)
    if not env:
        return
    r = _redis()
    if r is None:
        return
    if login is not None:
        env["login"] = login
    if scopes is not None:
        env["scopes"] = scopes
    env["updated_at"] = int(time.time())
    r.set(_key((user_id or "").strip()), json.dumps(env, ensure_ascii=False).encode("utf-8"))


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
    "set_token",
    "get_token",
    "delete_token",
    "has_token",
    "update_verification_meta",
    "get_status",
]

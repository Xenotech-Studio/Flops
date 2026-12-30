"""
每用户自配的第三方供应商 API key 仓库（BYOK）。

存储：Redis（db=7，user 库）key ``user_provider_keys:{user_id}`` → JSON ``{provider: api_key}``。
provider 为路由首段（``openrouter`` / ``minimax`` / ``dashscope`` / ``deepseek`` / ``kimicode`` / ``zhipu`` …），
与 model_id 的 market 前缀一致。

安全说明：历史供应商保持原存储。新增供应商（``xai``、``openai``、``gemini``、``anthropic``、``xingchiapi``）通过 data 的独立 AES-GCM
凭据槽加密，绑定用户与供应商，调用前短暂解密。未迁移无关历史供应商。

绝不把明文 key 回传客户端：对外只暴露「是否已配置」+ 末 4 位掩码（见 ``get_provider_key_status``）。
"""
from __future__ import annotations

from infra import redis_clients
from agent.llm_system import data as credential_data
import json
from typing import Any, Dict, Optional, Set, cast

# 走独立 AES-GCM 加密凭据槽的新增供应商（不落入明文 user_provider_keys:{uid} JSON）。
_ENCRYPTED_PROVIDERS = ("xai", "openai", "gemini", "anthropic", "xingchiapi")
_ENCRYPTED_PROVIDER_SET = frozenset(_ENCRYPTED_PROVIDERS)


def _redis():
    return redis_clients.redis_client_user


def _key(user_id: str) -> str:
    return f"user_provider_keys:{user_id}"


def _load_raw(user_id: str) -> Dict[str, str]:
    uid = (user_id or "").strip()
    if not uid:
        return {}
    r = _redis()
    if r is None:
        return {}
    raw = r.get(_key(uid))
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    data = cast(Dict[str, Any], data)
    # 仅保留 str→非空 str
    out: Dict[str, str] = {}
    for k, v in data.items():
        if isinstance(v, str) and v.strip():
            out[k.strip()] = v
    return out


def _store_raw(user_id: str, mapping: Dict[str, str]) -> None:
    r = _redis()
    if r is None:
        return
    rkey = _key(user_id)
    if not mapping:
        r.delete(rkey)
        return
    r.set(rkey, json.dumps(mapping, ensure_ascii=False).encode("utf-8"))


def get_user_provider_key(user_id: str, provider: str) -> Optional[str]:
    """返回该用户某供应商的明文 key（仅供 server 调 litellm 用，勿回传前端）。未配置则 None。"""
    p = (provider or "").strip()
    if not p:
        return None
    if p in _ENCRYPTED_PROVIDER_SET:
        return credential_data.read_encrypted_provider_key(user_id, p)
    return _load_raw(user_id).get(p)


def set_user_provider_key(user_id: str, provider: str, api_key: str) -> None:
    """写入/覆盖某供应商的 key。``api_key`` 为空串视为删除。"""
    uid = (user_id or "").strip()
    p = (provider or "").strip()
    if not uid or not p:
        return
    val = (api_key or "").strip()
    if p in _ENCRYPTED_PROVIDER_SET:
        prev_val = credential_data.read_encrypted_provider_key(uid, p) if p == "xingchiapi" else None
        credential_data.save_encrypted_provider_key(uid, p, val)
        if p == "xai" and not val:
            saved = credential_data.read_specialist_config(uid, "x_research")
            credential_data.write_specialist_config(uid, "x_research", {**saved, "enabled": False})
        elif p == "xingchiapi" and (not val or (prev_val or "").strip() != val):
            from agent.llm_system import xingchiapi_responses
            xingchiapi_responses.clear_user_models(uid)
        return
    mapping = _load_raw(uid)
    if not val:
        mapping.pop(p, None)
    else:
        mapping[p] = val
    _store_raw(uid, mapping)


def delete_user_provider_key(user_id: str, provider: str) -> None:
    set_user_provider_key(user_id, provider, "")


def has_user_provider_key(user_id: str, provider: str) -> bool:
    return bool(get_user_provider_key(user_id, provider))


def _mask(api_key: str) -> str:
    """末 4 位掩码，便于用户辨认自己配的是哪把 key（不泄露完整凭据）。"""
    s = (api_key or "").strip()
    if len(s) <= 4:
        return "••••"
    return "••••" + s[-4:]


def get_provider_key_status(user_id: str) -> Dict[str, Dict[str, object]]:
    """对外（前端）安全形态：``{provider: {"configured": True, "hint": "••••abcd"}}``。"""
    out: Dict[str, Dict[str, object]] = {}
    for p, v in _load_raw(user_id).items():
        if p in _ENCRYPTED_PROVIDER_SET:
            continue
        out[p] = {"configured": True, "hint": _mask(v)}
    for ep in _ENCRYPTED_PROVIDERS:
        status = credential_data.encrypted_provider_status(user_id, ep)
        if status["configured"]:
            out[ep] = status
    return out


def get_configured_providers(user_id: str) -> Set[str]:
    """该用户已配置 key 的供应商集合（路由首段）。"""
    providers = set(_load_raw(user_id).keys()) - _ENCRYPTED_PROVIDER_SET
    for ep in _ENCRYPTED_PROVIDERS:
        if credential_data.encrypted_provider_status(user_id, ep)["configured"]:
            providers.add(ep)
    return providers


__all__ = [
    "delete_user_provider_key",
    "get_configured_providers",
    "get_provider_key_status",
    "get_user_provider_key",
    "has_user_provider_key",
    "set_user_provider_key",
]

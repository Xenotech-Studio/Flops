"""Account-scoped realtime voice call preference storage (non-secret).

Stores only the user's chosen realtime provider, model, and voice under
``user_realtime_config:{user_id}``. API keys are NEVER written or read here;
credential readiness is derived solely from ``user_provider_keys.get_provider_key_status``.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Tuple, cast

from fastapi import HTTPException

from . import data, user_provider_keys

DEFAULT_OPENAI_REALTIME_MODEL = "gpt-realtime"
DEFAULT_QWEN_OMNI_REALTIME_MODEL = "qwen3-omni-flash-realtime"

REALTIME_PROVIDER_SPECS: Dict[str, Dict[str, Any]] = {
    "openai": {
        "provider": "openai",
        "byok_route": "openai",
        "default_model": DEFAULT_OPENAI_REALTIME_MODEL,
        "default_voice": "alloy",
        "models": (
            "gpt-realtime",
            "gpt-realtime-mini",
            "gpt-4o-realtime-preview",
        ),
        "voices": (
            "alloy",
            "ash",
            "ballad",
            "coral",
            "echo",
            "sage",
            "shimmer",
            "verse",
        ),
    },
    "qwen_omni": {
        "provider": "qwen_omni",
        "byok_route": "dashscope",
        "default_model": DEFAULT_QWEN_OMNI_REALTIME_MODEL,
        "default_voice": "Cherry",
        "models": (
            "qwen3-omni-flash-realtime",
            "qwen-omni-turbo-realtime",
        ),
        "voices": (
            "Cherry",
            "Serena",
            "Ethan",
            "Chelsie",
        ),
    },
}

_ALLOWED_FIELDS = frozenset({"provider", "model", "voice"})
_FORBIDDEN_SECRET_FIELDS = frozenset({"api_key", "key", "secret", "token"})


def _normalize_saved(raw: Mapping[str, Any]) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
    provider_raw = str(raw.get("provider") or "").strip().lower()
    if not provider_raw or provider_raw not in REALTIME_PROVIDER_SPECS:
        return False, None, None, None
    spec = REALTIME_PROVIDER_SPECS[provider_raw]
    model_raw = str(raw.get("model") or "").strip()
    voice_raw = str(raw.get("voice") or "").strip()
    model = model_raw if model_raw in spec["models"] else str(spec["default_model"])
    voice = voice_raw if voice_raw in spec["voices"] else str(spec["default_voice"])
    return True, provider_raw, model, voice


def get_realtime_config(
    user_id: str,
    *,
    key_status: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Return account-scoped realtime call preferences + client-safe BYOK readiness."""
    uid = (user_id or "").strip()
    status_map = key_status if key_status is not None else (
        user_provider_keys.get_provider_key_status(uid) if uid else {}
    )
    providers: Dict[str, Dict[str, Any]] = {}
    for pid, spec in REALTIME_PROVIDER_SPECS.items():
        byok_route = str(spec["byok_route"])
        raw_st: Any = status_map.get(byok_route)
        st_map: Optional[Dict[str, Any]] = cast(Dict[str, Any], raw_st) if isinstance(raw_st, dict) else None
        configured = bool(st_map is not None and st_map.get("configured"))
        hint = str(st_map.get("hint") or "") if configured and st_map is not None else None
        providers[pid] = {
            "provider": pid,
            "byok_route": byok_route,
            "configured": configured,
            "hint": hint,
            "default_model": spec["default_model"],
            "default_voice": spec["default_voice"],
            "models": list(spec["models"]),
            "voices": list(spec["voices"]),
            "stores_raw_audio": False,
        }

    saved_raw = data.read_realtime_config(uid) if uid else {}
    preference_saved, provider, model, voice = _normalize_saved(saved_raw)

    if not preference_saved or not provider:
        ready = False
        missing_reason: Optional[str] = "config_required"
    elif not providers[provider]["configured"]:
        ready = False
        missing_reason = "byok_key_required"
    else:
        ready = True
        missing_reason = None

    return {
        "preference_saved": preference_saved,
        "provider": provider,
        "model": model,
        "voice": voice,
        "ready": ready,
        "missing_reason": missing_reason,
        "providers": providers,
    }


def save_realtime_config(user_id: str, request: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate and persist non-secret realtime call preferences for ``user_id``."""
    uid = (user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="需要登录后才能保存实时通话配置。")

    keys = set(request.keys())
    if keys & _FORBIDDEN_SECRET_FIELDS:
        raise HTTPException(status_code=400, detail="实时通话偏好接口不接收密钥，请通过既有供应商 API Key 入口配置。")
    extra = keys - _ALLOWED_FIELDS
    if extra:
        raise HTTPException(status_code=400, detail=f"未知实时通话配置字段: {sorted(extra)}")

    raw_provider = request.get("provider")
    if raw_provider is None or (isinstance(raw_provider, str) and not raw_provider.strip()):
        data.write_realtime_config(uid, {})
        return get_realtime_config(uid)

    if not isinstance(raw_provider, str):
        raise HTTPException(status_code=400, detail="provider 必须为字符串。")
    provider = raw_provider.strip().lower()
    spec = REALTIME_PROVIDER_SPECS.get(provider)
    if spec is None:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的实时通话供应商: {provider}（仅支持 {sorted(REALTIME_PROVIDER_SPECS)}）",
        )

    raw_model = request.get("model")
    if raw_model is None or (isinstance(raw_model, str) and not raw_model.strip()):
        model = str(spec["default_model"])
    elif isinstance(raw_model, str) and raw_model.strip() in spec["models"]:
        model = raw_model.strip()
    else:
        raise HTTPException(
            status_code=400,
            detail=f"供应商 {provider} 不支持该实时模型: {raw_model}",
        )

    raw_voice = request.get("voice")
    if raw_voice is None or (isinstance(raw_voice, str) and not raw_voice.strip()):
        voice = str(spec["default_voice"])
    elif isinstance(raw_voice, str) and raw_voice.strip() in spec["voices"]:
        voice = raw_voice.strip()
    else:
        raise HTTPException(
            status_code=400,
            detail=f"供应商 {provider} 不支持该音色: {raw_voice}",
        )

    data.write_realtime_config(uid, {
        "provider": provider,
        "model": model,
        "voice": voice,
    })
    return get_realtime_config(uid)


__all__ = [
    "DEFAULT_OPENAI_REALTIME_MODEL",
    "DEFAULT_QWEN_OMNI_REALTIME_MODEL",
    "REALTIME_PROVIDER_SPECS",
    "get_realtime_config",
    "save_realtime_config",
]

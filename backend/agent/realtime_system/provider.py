"""BYOK credential resolution and RealtimeClient factory for Flops product calls.

Security invariants
-------------------
- Reuses ``agent.llm_system.user_provider_keys`` strictly:
  - ``openai`` reads exclusively from the per-user encrypted AES-GCM BYOK slot
    (NEVER falls back to server OpenRouter keys or process ``OPENAI_API_KEY`` env).
  - ``qwen_omni`` reads the user's ``dashscope`` BYOK key (no silent fallback to
    unconfigured paid server keys).
- Never logs, serializes, or returns raw API keys to callers or clients;
  status endpoints expose only ``configured`` + last-4 mask via ``get_provider_key_status``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Literal, Optional

from flops_agent.providers import OpenAIRealtimeClient, QwenOmniRealtimeClient
from flops_agent.realtime import RealtimeClient, RealtimeTransportFactory

from agent.llm_system import realtime_config, user_provider_keys
from agent.realtime_system.protocol import (
    MEDIA_TOPOLOGY,
    PROTOCOL_VERSION,
    RealtimeProviderName,
)

DEFAULT_OPENAI_REALTIME_MODEL = "gpt-realtime"
DEFAULT_QWEN_OMNI_REALTIME_MODEL = "qwen3-omni-flash-realtime"

_PROVIDER_TO_BYOK_ROUTE: Dict[RealtimeProviderName, str] = {
    "openai": "openai",
    "qwen_omni": "dashscope",
}

_PROVIDER_DEFAULT_MODEL: Dict[RealtimeProviderName, str] = {
    "openai": DEFAULT_OPENAI_REALTIME_MODEL,
    "qwen_omni": DEFAULT_QWEN_OMNI_REALTIME_MODEL,
}


class RealtimeCredentialError(RuntimeError):
    """Raised when the user has not configured a required BYOK realtime key."""

    def __init__(self, code: str, message: str, *, provider: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.provider = provider


@dataclass(frozen=True)
class ResolvedRealtimeProvider:
    provider: RealtimeProviderName
    byok_route: str
    model: str
    client: RealtimeClient


RealtimeClientFactory = Callable[
    [RealtimeProviderName, str, str, Literal["ga", "beta"], Optional[RealtimeTransportFactory]],
    RealtimeClient,
]


def default_realtime_client_factory(
    provider: RealtimeProviderName,
    api_key: str,
    model: str,
    openai_api_mode: Literal["ga", "beta"],
    transport: Optional[RealtimeTransportFactory],
) -> RealtimeClient:
    if provider == "openai":
        return OpenAIRealtimeClient(
            api_key=api_key,
            model=model,
            api_mode=openai_api_mode,
            transport=transport,
        )
    return QwenOmniRealtimeClient(
        api_key=api_key,
        model=model,
        transport=transport,
    )


def resolve_user_realtime_client(
    *,
    user_id: str,
    provider: RealtimeProviderName,
    model: Optional[str] = None,
    openai_api_mode: Literal["ga", "beta"] = "ga",
    transport: Optional[RealtimeTransportFactory] = None,
    client_factory: Optional[RealtimeClientFactory] = None,
) -> ResolvedRealtimeProvider:
    """Resolve the user's BYOK key and construct a provider :class:`RealtimeClient`.

    Strictly enforces per-user BYOK isolation: raises :class:`RealtimeCredentialError`
    when the user has not configured a key for the requested provider route.
    """
    uid = (user_id or "").strip()
    if not uid:
        raise RealtimeCredentialError(
            "unauthorized",
            "Authenticated user_id is required for realtime calls",
            provider=provider,
        )
    byok_route = _PROVIDER_TO_BYOK_ROUTE[provider]
    api_key = user_provider_keys.get_user_provider_key(uid, byok_route)
    if not api_key or not api_key.strip():
        raise RealtimeCredentialError(
            "byok_key_required",
            f"Realtime provider {provider!r} requires a user BYOK API key for {byok_route!r}",
            provider=provider,
        )
    resolved_model = (model or "").strip() or _PROVIDER_DEFAULT_MODEL[provider]
    factory = client_factory or default_realtime_client_factory
    client = factory(provider, api_key.strip(), resolved_model, openai_api_mode, transport)
    return ResolvedRealtimeProvider(
        provider=provider,
        byok_route=byok_route,
        model=resolved_model,
        client=client,
    )


def get_realtime_provider_status(user_id: str) -> Dict[str, Any]:
    """Return client-safe BYOK readiness & contract metadata (NEVER raw keys)."""
    key_status = user_provider_keys.get_provider_key_status(user_id)
    providers: Dict[str, Dict[str, Any]] = {}
    for rt_provider, byok_route in _PROVIDER_TO_BYOK_ROUTE.items():
        st = key_status.get(byok_route)
        configured = bool(st and st.get("configured"))
        hint = str(st.get("hint") or "") if configured and isinstance(st, dict) else None
        providers[rt_provider] = {
            "provider": rt_provider,
            "byok_route": byok_route,
            "configured": configured,
            "hint": hint,
            "default_model": _PROVIDER_DEFAULT_MODEL[rt_provider],
            "stores_raw_audio": False,
        }
    return {
        "protocol_version": PROTOCOL_VERSION,
        "media_topology": MEDIA_TOPOLOGY,
        "stores_raw_audio": False,
        "providers": providers,
        "realtime_config": realtime_config.get_realtime_config(user_id, key_status=key_status),
    }


__all__ = [
    "DEFAULT_OPENAI_REALTIME_MODEL",
    "DEFAULT_QWEN_OMNI_REALTIME_MODEL",
    "RealtimeClientFactory",
    "RealtimeCredentialError",
    "ResolvedRealtimeProvider",
    "default_realtime_client_factory",
    "get_realtime_provider_status",
    "resolve_user_realtime_client",
]

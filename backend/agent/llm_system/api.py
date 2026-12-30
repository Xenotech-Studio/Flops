"""
Model configuration routes.

GET  /api/models/config
POST /api/models/select
POST /api/models/allowlist
POST /api/models/provider_allowlist
POST /api/models/provider_key      （配置/清除自己的某供应商 API key，BYOK）
"""
import asyncio
from typing import Any, Dict, List, cast

from fastapi import APIRouter, Depends, HTTPException

from subsystems.auth_system.current_user import get_current_user_id
from agent.llm_system.model_config import (
    KNOWN_ALLOWLIST_PROVIDER_KEYS,
    ensure_byok_provider_allowlisted,
    get_model_config_payload,
    get_model_provider_key,
    set_user_selected_model,
    set_conversation_model,
    set_user_allowlist,
    set_user_provider_allowlist,
)
from agent.llm_system import realtime_config, user_provider_keys, x_research, xai_auth, xingchiapi_responses
from agent.llm_system.auxiliary_model import test_provider_api_key

from .request_capture_api import router as request_capture_router

router = APIRouter()
router.include_router(request_capture_router)

# 可 BYOK 配置 key 的供应商（排除系统内部的 official / flops / other，以及走 OAuth 而非
# API key 的 siwc —— 它的连接/断开在 /api/user/siwc/*）
_BYOK_PROVIDERS = frozenset(
    k for k in KNOWN_ALLOWLIST_PROVIDER_KEYS if k not in ("official", "flops", "other", "siwc")
)


@router.get("/api/models/config")
async def get_model_config(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """获取当前用户可用模型列表与已选择模型"""
    return get_model_config_payload(user_id)


@router.post("/api/models/select")
async def set_model_config(request: Dict[str, Any], user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """设置模型（云端持久化）。
    body 带 conversation_id → 仅改该对话的模型（对话级，可中途切换）；
    不带 → 改用户级默认模型（新对话的种子）。"""
    raw_cid = request.get("conversation_id")
    conversation_id = raw_cid.strip() if isinstance(raw_cid, str) else ""
    raw_model = request.get("model")
    model_name = raw_model if isinstance(raw_model, str) else ""
    if conversation_id:
        selected = set_conversation_model(user_id, conversation_id, model_name)
        payload = get_model_config_payload(user_id)
        provider_map = payload.get("model_provider_keys")
        if isinstance(provider_map, dict) and selected and selected not in provider_map:
            cast(Dict[str, str], provider_map)[selected] = get_model_provider_key(selected)
        payload["message"] = f"Conversation model updated to {selected}"
        payload["conversation_id"] = conversation_id
        payload["conversation_model"] = selected
        return payload
    selected = set_user_selected_model(user_id, model_name)
    payload = get_model_config_payload(user_id)
    payload["message"] = f"Default model updated to {selected}"
    return payload


@router.post("/api/models/allowlist")
async def set_model_allowlist(request: Dict[str, Any], user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """设置当前用户的模型 allowlist（打勾列表）。body: {"model_ids": ["id1", "id2", ...]}"""
    model_ids = request.get("model_ids")
    if not isinstance(model_ids, list):
        raise HTTPException(status_code=400, detail="model_ids must be a list of model ids")
    ids = set_user_allowlist(user_id, cast(List[Any], model_ids))
    payload = get_model_config_payload(user_id)
    payload["message"] = f"Allowlist updated ({len(ids)} models)"
    return payload


@router.post("/api/models/provider_allowlist")
async def set_provider_allowlist(request: Dict[str, Any], user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """设置当前用户的供应商 allowlist。body: {"providers": ["openrouter", "flops", ...]}（model_id 前缀段）；兼容旧版人读标签。"""
    providers = request.get("providers")
    if not isinstance(providers, list):
        raise HTTPException(status_code=400, detail="providers must be a list of provider keys")
    saved = set_user_provider_allowlist(user_id, cast(List[Any], providers))
    payload = get_model_config_payload(user_id)
    payload["message"] = f"Provider allowlist updated ({len(saved)} providers)"
    return payload


@router.post("/api/models/provider_key")
async def set_provider_key(request: Dict[str, Any], user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """配置/清除当前用户某供应商的 API key（BYOK）。
    body: {"provider": "openrouter", "api_key": "sk-..."}；api_key 为空串视为清除。
    安全：明文 key 不回传，载荷里只给掩码状态（provider_key_status）。"""
    provider = str(request.get("provider") or "").strip()
    if provider not in _BYOK_PROVIDERS:
        raise HTTPException(
            status_code=400,
            detail=f"provider must be one of {sorted(_BYOK_PROVIDERS)}",
        )
    api_key = request.get("api_key")
    if not isinstance(api_key, str):
        raise HTTPException(status_code=400, detail="api_key must be a string")
    if provider == "xai" and request.get("purpose", "x_research") != "x_research":
        raise HTTPException(400, "该配置仅用于 X 信息研究。")
    if provider == "xingchiapi" and not xingchiapi_responses.is_valid_api_key_format(api_key):
        raise HTTPException(400, "API Key 格式无效（仅允许可打印 ASCII 字符且不超过 4096 字符）。")
    if provider in ("xai", "openai", "gemini", "anthropic") and (len(api_key) > 4096 or any(c in api_key for c in "\r\n")):
        raise HTTPException(400, "API Key 格式无效。")
    was_configured = user_provider_keys.has_user_provider_key(user_id, provider)
    try:
        user_provider_keys.set_user_provider_key(user_id, provider, api_key)
    except Exception:
        raise HTTPException(503, "保存供应商密钥失败，请稍后重试。") from None
    # 星驰 API 支持按个人 key 自动发现 /v1/models（短超时尽力拉取，失败不阻断保存，静态保底 gpt-6.1-sol 仍可用）。
    discovery_result: Dict[str, Any] | None = None
    if provider == "xingchiapi" and api_key.strip():
        discovery_result = await asyncio.to_thread(
            xingchiapi_responses.refresh_user_models_best_effort, user_id, api_key.strip()
        )
    # 首次绑定一个聊天 BYOK 供应商时，若用户此前保存过自定义 allowlist / provider_allowlist，
    # 顺手把该供应商及其模型补进白名单（与 SIWC 连接语义一致），避免老用户刚绑好 key 却看到 0 个可用模型；
    # 仅在从无到有时补进，避免更换已有 key 时覆盖用户主动取消勾选的模型。
    if api_key.strip() and not was_configured and provider != "xai":
        ensure_byok_provider_allowlisted(user_id, provider)
    payload = get_model_config_payload(user_id)
    if discovery_result is not None:
        payload["catalog_discovery"] = discovery_result
    payload["message"] = (
        f"Cleared API key for {provider}" if not api_key.strip() else f"Saved API key for {provider}"
    )
    return payload


@router.post("/api/models/provider_key/test")
async def test_provider_key(request: Dict[str, Any], user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """测试某供应商的 API key 是否可用（用提供的 key 跑一次最小 completion，不落库）。
    body: {"provider": "openrouter", "api_key": "sk-..."}。返回 {ok, message}。"""
    provider = str(request.get("provider") or "").strip()
    if provider not in _BYOK_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"provider must be one of {sorted(_BYOK_PROVIDERS)}")
    raw = request.get("api_key")
    key = (raw if isinstance(raw, str) else "").strip()
    # 没填新 key → 用已存的老 key 测（重新配置弹窗里直接点测试）
    if not key:
        key = user_provider_keys.get_user_provider_key(user_id, provider) or ""
    if not key:
        raise HTTPException(status_code=400, detail="没有可测试的 API Key（请先填入）")
    if provider == "xai":
        if request.get("mode", "auth_only") != "auth_only" or len(key) > 4096 or any(c in key for c in "\r\n"):
            raise HTTPException(400, "xAI 仅支持 auth_only 密钥检查，请检查输入。")
        return await xai_auth.check_api_key(key)
    if provider == "xingchiapi" and not xingchiapi_responses.is_valid_api_key_format(key):
        raise HTTPException(400, "API Key 格式无效（仅允许可打印 ASCII 字符且不超过 4096 字符）。")
    if provider in ("openai", "gemini", "anthropic") and (len(key) > 4096 or any(c in key for c in "\r\n")):
        raise HTTPException(400, "API Key 格式无效。")
    ok, message = await asyncio.to_thread(test_provider_api_key, provider, key)
    return {"ok": ok, "message": message}


@router.post("/api/models/provider_models/refresh")
async def refresh_provider_models(request: Dict[str, Any], user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """按用户已保存的个人 API Key 刷新支持目录发现的 BYOK 供应商模型列表（如 xingchiapi /v1/models）。

    注意：绝不透传上游 401，避免与 Flops 登录态失效 401 语义冲突（缺 Key → 400，上游鉴权拒绝 → 422）。
    """
    provider = str(request.get("provider") or "").strip()
    if provider != xingchiapi_responses.XINGCHIAPI_PROVIDER_KEY:
        raise HTTPException(status_code=400, detail=f"provider '{provider}' does not support model discovery refresh")
    try:
        refreshed = await asyncio.to_thread(xingchiapi_responses.refresh_user_models, user_id)
    except xingchiapi_responses.XingchiCatalogError as exc:
        status = 422 if exc.status == 401 else exc.status
        raise HTTPException(status_code=status, detail=exc.code) from None
    except Exception:
        raise HTTPException(status_code=503, detail="catalog_unavailable") from None
    payload = get_model_config_payload(user_id)
    payload["refreshed_provider"] = provider
    payload["discovered_model_count"] = len(cast(List[Any], refreshed.get("models") or []))
    payload["models_at"] = refreshed.get("queried_at")
    payload["source_format"] = refreshed.get("source_format")
    payload["message"] = f"Refreshed {provider} model catalog ({payload['discovered_model_count']} models)"
    return payload


@router.post("/api/models/specialist_config")
async def set_specialist_config(request: Dict[str, Any], user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    try:
        x_research.save_config(user_id, request)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "保存 X 研究配置失败，请稍后重试。") from None
    return get_model_config_payload(user_id)


@router.get("/api/models/realtime_config")
async def get_user_realtime_config(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """获取当前用户已保存的实时语音通话配置及个人 BYOK Key 就绪状态（绝不返回明文密钥）。"""
    return realtime_config.get_realtime_config(user_id)


@router.post("/api/models/realtime_config")
async def set_user_realtime_config(request: Dict[str, Any], user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """保存或清空当前用户的实时语音通话供应商/模型/音色偏好（不接收或写入任何密钥）。"""
    try:
        saved = realtime_config.save_realtime_config(user_id, request)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "保存实时通话配置失败，请稍后重试。") from None
    payload = get_model_config_payload(user_id)
    payload["realtime_config"] = saved
    payload["message"] = "Realtime voice call configuration updated"
    return payload

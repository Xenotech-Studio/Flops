"""
Model configuration routes.

GET  /api/models/config
POST /api/models/select
POST /api/models/allowlist
POST /api/models/provider_allowlist
"""
from fastapi import APIRouter, Depends, HTTPException

import app_state
from helpers.model_config import (
    get_model_config_payload,
    set_user_selected_model,
    set_user_allowlist,
    set_user_provider_allowlist,
)

router = APIRouter()
get_current_user_id = app_state.get_current_user_id


@router.get("/api/models/config")
async def get_model_config(user_id: str = Depends(get_current_user_id)):
    """获取当前用户可用模型列表与已选择模型"""
    return get_model_config_payload(user_id)


@router.post("/api/models/select")
async def set_model_config(request: dict, user_id: str = Depends(get_current_user_id)):
    """设置当前用户使用的模型（云端持久化）"""
    selected = set_user_selected_model(user_id, request.get("model"))
    payload = get_model_config_payload(user_id)
    payload["message"] = f"Model updated to {selected}"
    return payload


@router.post("/api/models/allowlist")
async def set_model_allowlist(request: dict, user_id: str = Depends(get_current_user_id)):
    """设置当前用户的模型 allowlist（打勾列表）。body: {"model_ids": ["id1", "id2", ...]}"""
    model_ids = request.get("model_ids")
    if not isinstance(model_ids, list):
        raise HTTPException(status_code=400, detail="model_ids must be a list of model ids")
    ids = set_user_allowlist(user_id, model_ids)
    payload = get_model_config_payload(user_id)
    payload["message"] = f"Allowlist updated ({len(ids)} models)"
    return payload


@router.post("/api/models/provider_allowlist")
async def set_provider_allowlist(request: dict, user_id: str = Depends(get_current_user_id)):
    """设置当前用户的供应商 allowlist。body: {"providers": ["openrouter", "flops", ...]}（model_id 前缀段）；兼容旧版人读标签。"""
    providers = request.get("providers")
    if not isinstance(providers, list):
        raise HTTPException(status_code=400, detail="providers must be a list of provider keys")
    saved = set_user_provider_allowlist(user_id, providers)
    payload = get_model_config_payload(user_id)
    payload["message"] = f"Provider allowlist updated ({len(saved)} providers)"
    return payload

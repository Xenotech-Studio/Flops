"""
Sign in with ChatGPT（SIWC）路由 —— 用户把自己的 ChatGPT 订阅接进 Flops。

端点（全部按已鉴权 user_id 严格 per-user）：
- POST /api/user/siwc/authorize-url  生成授权 URL（PKCE 暂存服务端，TTL 15min）
- POST /api/user/siwc/cancel         仅清理本次 state 的待授权状态，不断开已有连接
- POST /api/user/siwc/exchange       body {callback_url}：用回调里的 code 换令牌并落库
- GET  /api/user/siwc/status         连接状态（邮箱 / 过期时间 / 模型清单，无令牌）
- POST /api/user/siwc/refresh-models 重拉一次模型清单（顺带验证令牌仍可续）
- POST /api/user/siwc/disconnect     断开连接（清令牌）

官方 OAuth 只允许本机回调 ``http://127.0.0.1:1455/auth/callback``，Web 版拿不到回调，
故流程是「服务端给 URL → 用户新窗口授权 → 回调页打不开（正常）→ 用户复制地址栏整条 URL
粘回设置页 → 这里的 exchange 换令牌」。

安全：access/refresh token 绝不回传客户端、绝不进日志（见 siwc_tokens 的对外安全形态）。
所有网络调用都在 siwc_tokens 内部走同步 httpx + 代理，这里一律 ``asyncio.to_thread`` 包一层，
别钉死事件循环。
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException

from subsystems.auth_system.current_user import get_current_user_id
from agent.llm_system import model_config, siwc_tokens
from agent.llm_system.model_identity import make_model_id
from agent.llm_system.siwc_tokens import SiwcAuthExpired, SiwcError

router = APIRouter()


def _adopt_models_into_allowlists(user_id: str) -> None:
    """刚连上：把 siwc 供应商与其模型补进用户**已保存**的 allowlist。

    用户没保存过 allowlist（默认全勾全允许）时这两步都是空操作；保存过的老用户不补的话，
    登录完 ChatGPT 仍看不到模型——得自己去设置里勾供应商，体验上像是没生效。
    """
    model_config.ensure_provider_allowlisted(user_id, siwc_tokens.SIWC_PROVIDER_KEY)
    ids = [
        make_model_id(user_id, siwc_tokens.SIWC_MARKET_PREFIX + str(m.get("slug") or ""))
        for m in siwc_tokens.get_user_siwc_models(user_id)
        if str(m.get("slug") or "").strip()
    ]
    model_config.ensure_models_allowlisted(user_id, ids)


@router.post("/api/user/siwc/authorize-url")
async def siwc_authorize_url(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """生成 ChatGPT 授权 URL；前端用它开新窗口让用户登录。"""
    try:
        return await asyncio.to_thread(siwc_tokens.start_authorization, user_id)
    except SiwcError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/api/user/siwc/cancel")
async def siwc_cancel(
    request: Dict[str, Any], user_id: str = Depends(get_current_user_id)
) -> Dict[str, Any]:
    """Closing a dialog cancels only its own pending authorization, not credentials."""
    state = request.get("state")
    if not isinstance(state, str):
        raise HTTPException(status_code=400, detail="invalid_authorization_state")
    try:
        cancelled = await asyncio.to_thread(siwc_tokens.cancel_authorization, user_id, state)
    except SiwcError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"cancelled": cancelled}


@router.post("/api/user/siwc/exchange")
async def siwc_exchange(
    request: Dict[str, Any], user_id: str = Depends(get_current_user_id)
) -> Dict[str, Any]:
    """用用户粘回的回调 URL 完成连接。body: {"callback_url": "http://127.0.0.1:1455/auth/callback?code=..."}"""
    raw = request.get("callback_url")
    callback_url = raw.strip() if isinstance(raw, str) else ""
    if not callback_url:
        raise HTTPException(status_code=400, detail="callback_url 不能为空")
    try:
        status = await asyncio.to_thread(siwc_tokens.complete_authorization, user_id, callback_url)
    except SiwcAuthExpired as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except SiwcError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _adopt_models_into_allowlists(user_id)
    return status


@router.get("/api/user/siwc/status")
async def siwc_status(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """当前用户的 ChatGPT 连接状态（不含令牌）。"""
    return siwc_tokens.get_public_status(user_id)


@router.post("/api/user/siwc/refresh-models")
async def siwc_refresh_models(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """重拉模型清单（也是「连接是否还活着」的最轻量体检）。"""
    try:
        await asyncio.to_thread(siwc_tokens.refresh_user_siwc_models, user_id)
    except SiwcAuthExpired as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except SiwcError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    # Refresh metadata only: preserve explicit provider/model selections, including unchecked models.
    # SIWC windows are resolved directly from the owner catalog, without a static budget cache.
    return siwc_tokens.get_public_status(user_id)


@router.post("/api/user/siwc/disconnect")
async def siwc_disconnect(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """断开连接：清除该用户的 ChatGPT 令牌（本地清除，不去官方撤销会话）。"""
    siwc_tokens.delete_user_siwc(user_id)
    return {"message": "已断开 ChatGPT 连接", **siwc_tokens.get_public_status(user_id)}

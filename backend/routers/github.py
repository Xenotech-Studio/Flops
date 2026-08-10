"""GitHub 集成路由（独立于 models.py 的 BYOK 端点）。

端点（均按已鉴权 user_id 严格 per-user）：
- POST   /api/integrations/github/token       配置 / 更新自己的 GitHub token（校验通过才落库）
- DELETE /api/integrations/github/token       清除自己的 GitHub token
- GET    /api/integrations/github/status      查看已配置状态（掩码 hint + login + scopes，无明文）
- POST   /api/integrations/github/token/test  校验 token（提供的或已存的），回显 login/scopes

安全：明文 token **绝不回传**（只回掩码 hint / login / scopes）；token 落库前经 AES-GCM 加密
（见 tools.github.credentials）。凭证仓库与 llm_system.user_provider_keys 完全隔离。
"""
from fastapi import APIRouter, Depends, HTTPException

import app_state
from tools.github import credentials as github_credentials
from tools.github.client import verify_token
from tools.github.redact import RedactedToken

router = APIRouter()
get_current_user_id = app_state.get_current_user_id


@router.get("/api/integrations/github/status")
async def github_status(user_id: str = Depends(get_current_user_id)):
    """当前用户的 GitHub 集成状态（不含明文 token）。"""
    return github_credentials.get_status(user_id)


@router.post("/api/integrations/github/token")
async def set_github_token(request: dict, user_id: str = Depends(get_current_user_id)):
    """配置 / 更新 GitHub token。body: {"token": "ghp_...", "kind": "pat"}。

    token 为空串视为清除。非空时先向 GitHub 校验，校验失败则不落库（400）。
    """
    raw = request.get("token")
    if not isinstance(raw, str):
        raise HTTPException(status_code=400, detail="token 必须是字符串")
    token = raw.strip()
    if not token:
        github_credentials.delete_token(user_id)
        return {"message": "已清除 GitHub token", **github_credentials.get_status(user_id)}

    kind = str(request.get("kind") or "pat").strip() or "pat"
    verdict = await verify_token(RedactedToken(token))
    if not verdict.get("ok"):
        raise HTTPException(status_code=400, detail=f"token 校验失败：{verdict.get('error') or '未知错误'}")

    github_credentials.set_token(
        user_id, token, kind=kind, login=verdict.get("login"), scopes=verdict.get("scopes")
    )
    return {
        "message": "已保存 GitHub token",
        "login": verdict.get("login"),
        "scopes": verdict.get("scopes"),
        **github_credentials.get_status(user_id),
    }


@router.delete("/api/integrations/github/token")
async def delete_github_token(user_id: str = Depends(get_current_user_id)):
    github_credentials.delete_token(user_id)
    return {"message": "已清除 GitHub token", "configured": False}


@router.post("/api/integrations/github/token/test")
async def test_github_token(request: dict, user_id: str = Depends(get_current_user_id)):
    """校验 token：body 带 token 则测该 token（不落库）；否则测已存 token。回 {ok, login, scopes}。"""
    raw = request.get("token")
    token = raw.strip() if isinstance(raw, str) else ""
    if not token:
        stored = github_credentials.get_token(user_id)
        if not stored:
            raise HTTPException(status_code=400, detail="没有可测试的 token（请先填入）")
        verdict = await verify_token(stored)
        # 测已存 token 通过 → 回填最新 login/scopes
        if verdict.get("ok"):
            github_credentials.update_verification_meta(
                user_id, login=verdict.get("login"), scopes=verdict.get("scopes")
            )
    else:
        verdict = await verify_token(RedactedToken(token))
    return {
        "ok": bool(verdict.get("ok")),
        "login": verdict.get("login"),
        "scopes": verdict.get("scopes"),
        "message": verdict.get("error") if not verdict.get("ok") else "token 有效",
    }

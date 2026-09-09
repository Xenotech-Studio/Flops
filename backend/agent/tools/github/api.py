"""GitHub 集成路由 —— 纯 OAuth（无手动 PAT 录入）。

端点（除 OAuth callback 外均按已鉴权 user_id 严格 per-user）：
- GET    /api/integrations/github/status         查看连接状态（login + scopes + oauth_available，无明文 token）
- GET    /api/integrations/github/oauth/start     发起 OAuth 授权（Query access_token，因是顶层跳转无 Bearer 头）
- GET    /api/integrations/github/oauth/callback  GitHub 回调：校验 state → 换 token → 加密落库 → 回跳前端
- DELETE /api/integrations/github/token           断开连接（清除该用户凭证）

安全：明文 token **绝不回传**（只回 login / scopes / 掩码 hint）；access/refresh token 经 AES-GCM
加密落库（见 tools.github.credentials）。凭证仓库与 llm_system.user_provider_keys 完全隔离。
OAuth：state 一次性防 CSRF；client_secret / code / token 绝不进日志。
"""
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse

from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id
from agent.tools.github import credentials as github_credentials
from agent.tools.github import oauth as github_oauth
from agent.tools.github.client import verify_token
from agent.tools.github.redact import RedactedToken

router = APIRouter()


def _frontend_redirect(github_oauth_status: str, reason: str = "") -> RedirectResponse:
    """回跳前端 SPA，带 ?github_oauth=success|error[&reason=...]（供前端提示）。"""
    params = {"github_oauth": github_oauth_status}
    if reason:
        params["reason"] = reason
    base = github_oauth.frontend_url().rstrip("/")
    return RedirectResponse(url=f"{base}/?{urlencode(params)}", status_code=302)


@router.get("/api/integrations/github/status")
async def github_status(user_id: str = Depends(get_current_user_id)):
    """当前用户的 GitHub 连接状态（不含明文 token）+ 本站是否已配置 OAuth。"""
    return {**github_credentials.get_status(user_id), "oauth_available": github_oauth.is_configured()}


@router.delete("/api/integrations/github/token")
async def disconnect_github(user_id: str = Depends(get_current_user_id)):
    """断开连接：清除该用户的 GitHub 凭证（OAuth 或历史 PAT 信封均清）。"""
    github_credentials.delete_token(user_id)
    return {"message": "已断开 GitHub 连接", "configured": False}


@router.get("/api/integrations/github/oauth/start")
async def github_oauth_start(access_token: str = Query(..., description="用户 access_token（顶层跳转无法带 Bearer 头，故走 query）")):
    """发起 GitHub OAuth 授权：校验用户 → 建一次性 state → 302 跳 GitHub 授权页。

    因为是浏览器顶层导航（window.location），无法携带 Authorization 头，
    故用 access_token query 参数解析用户身份（与 WS 路由同惯例）。
    """
    if not github_oauth.is_configured():
        raise HTTPException(status_code=503, detail="本站未配置 GitHub OAuth，请联系管理员在 config.py 配置")
    r = redis_clients.redis_client_user
    if r is None:
        raise HTTPException(status_code=503, detail="Redis 未就绪")
    from subsystems.user_system import get_user_id_from_token

    user_id = get_user_id_from_token(access_token, r)  # pyright: ignore[reportArgumentType] —— user_system 是独立子模块，其签名标的是 redis.Redis；同一份 redis-py 实例满足两边
    if not user_id:
        raise HTTPException(status_code=403, detail="无效的 access token")
    state = github_oauth.store_state(user_id)
    if not state:
        raise HTTPException(status_code=503, detail="无法创建授权会话")
    return RedirectResponse(url=github_oauth.build_authorize_url(state), status_code=302)


@router.get("/api/integrations/github/oauth/callback")
async def github_oauth_callback(
    code: str = Query(None),
    state: str = Query(None),
    error: str = Query(None),
):
    """GitHub 回调：校验 state → code 换 token → 加密落库 → 回跳前端（带 success/error）。

    本端点由 GitHub 以浏览器 302 调达，无 Bearer 头；用户身份来自 state→user_id 映射。
    所有失败路径均回跳前端带 error 参数，不抛裸 500。
    """
    if error:
        return _frontend_redirect("error", error)
    if not code or not state:
        return _frontend_redirect("error", "missing_code_or_state")

    user_id = github_oauth.consume_state(state)
    if not user_id:
        return _frontend_redirect("error", "bad_state")

    res = await github_oauth.exchange_code(code)
    if not res.get("ok"):
        return _frontend_redirect("error", "exchange_failed")

    access = res["access_token"]
    # 用 access token 探 login / scopes（GET /user 的 X-OAuth-Scopes）
    verdict = await verify_token(RedactedToken(access))
    login = verdict.get("login") if verdict.get("ok") else None
    scopes = verdict.get("scopes") if verdict.get("ok") else None
    # 回退：若 /user 未给 scopes，用 token 响应里的 scope 串
    if not scopes and res.get("scope"):
        scopes = [s for s in str(res["scope"]).replace(",", " ").split() if s]

    github_credentials.set_oauth_credentials(
        user_id,
        access_token=access,
        refresh_token=res.get("refresh_token"),
        expires_in=res.get("expires_in"),
        login=login,
        scopes=scopes,
    )
    return _frontend_redirect("success")


# ── Cocoder Git 面板：commit CI 状态（GitHub Actions）─────────────────────────
# 批量口径：一次 actions/runs 列表（per_page=100，最近的 run 覆盖 graph 可见区）按 head_sha
# 建映射——绝不 per-commit 拉 check-runs（N 个可见 commit = N 请求，限流杀手）。
# 归一化参考 tools.py github_pr 的 checks action；30s 进程内 TTL 缓存吸收多面板/双端重复刷新。
# 本段自包含（含自己的 import），不动上方 OAuth 路由的任何一行。
import re
import time
from typing import Any, Dict, List, Tuple, cast

from agent.tools.github.client import ensure_valid_token, github_request

_CI_REPO_RE = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")
_CI_TTL_SECONDS = 30.0
_CI_CACHE_MAX = 512
# f"{user_id}|{owner/name}" → (monotonic_ts, payload)
_ci_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

# run 完结论的聚合优先级：任一失败类 → failure；有在跑/排队 → in_progress；
# 有待批准 → action_required；有成功 → success；全是 skipped/cancelled/neutral → neutral。
_CI_FAILURE_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
_CI_PENDING_STATUSES = {"queued", "in_progress", "waiting", "pending", "requested"}


def _ci_aggregate_state(runs: List[Dict[str, Any]]) -> str:
    concls = {str(r.get("conclusion") or "") for r in runs}
    statuses = {str(r.get("status") or "") for r in runs}
    if concls & _CI_FAILURE_CONCLUSIONS:
        return "failure"
    if statuses & _CI_PENDING_STATUSES:
        return "in_progress"
    if "action_required" in concls:
        return "action_required"
    if "success" in concls:
        return "success"
    return "neutral"


@router.get("/api/github/ci_status")
async def github_ci_status(
    repo: str = Query(..., description="owner/name（前端已确认 remote 指向 github.com 才会调）"),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """按仓库批量取最近 workflow run 的 head_sha → CI 状态映射（供 git graph 行徽标）。

    返回 { repo, shas: { <sha>: { state, runs: [{name,status,conclusion,html_url}] } } }。
    未连接 GitHub → 401（前端据此整列静默隐藏）；仓库无权限/不存在 → 200 空映射（同样静默）。
    """
    repo_key = str(repo or "").strip()
    if not _CI_REPO_RE.match(repo_key):
        raise HTTPException(status_code=400, detail="repo 需为 owner/name 形式")

    cache_key = f"{user_id}|{repo_key}"
    now = time.monotonic()
    hit = _ci_cache.get(cache_key)
    if hit and now - hit[0] < _CI_TTL_SECONDS:
        return hit[1]

    tok = await ensure_valid_token(user_id)
    if not tok.get("ok") or not tok.get("token"):
        raise HTTPException(status_code=401, detail=str(tok.get("error") or "GitHub 未连接"))

    owner, name = repo_key.split("/", 1)
    resp = await github_request(
        tok["token"], "GET", f"/repos/{owner}/{name}/actions/runs", params={"per_page": 100}
    )
    if not resp.get("ok"):
        status = int(resp.get("status") or 0)
        if status == 401:
            raise HTTPException(status_code=401, detail=str(resp.get("error") or "GitHub 鉴权失败"))
        if status in (403, 404):
            # 无权限 / 不存在 / Actions 未启用：按「无 CI 数据」静默降级，别把 git 面板搞出报错
            empty: Dict[str, Any] = {"repo": repo_key, "shas": {}}
            _ci_cache[cache_key] = (now, empty)
            return empty
        raise HTTPException(status_code=502, detail=str(resp.get("error") or "GitHub API 失败"))

    data = cast(Dict[str, Any], resp.get("data") or {})
    raw_runs: List[Any] = data.get("workflow_runs") or []
    runs_by_sha: Dict[str, List[Dict[str, Any]]] = {}
    for r_any in raw_runs:
        if not isinstance(r_any, dict):
            continue
        r = cast(Dict[str, Any], r_any)
        sha = str(r.get("head_sha") or "").lower()
        if not sha:
            continue
        lst = runs_by_sha.setdefault(sha, [])
        run_name = r.get("name")
        # 同一 workflow 对同一 SHA 的多次 run（重跑）：列表新→旧，同名只保留最新一次
        if any(x.get("name") == run_name for x in lst):
            continue
        lst.append(
            {
                "name": run_name,
                "status": r.get("status"),
                "conclusion": r.get("conclusion"),
                "html_url": r.get("html_url"),
            }
        )

    shas: Dict[str, Any] = {
        sha: {"state": _ci_aggregate_state(lst), "runs": lst} for sha, lst in runs_by_sha.items()
    }
    payload: Dict[str, Any] = {"repo": repo_key, "shas": shas}
    if len(_ci_cache) >= _CI_CACHE_MAX:
        _ci_cache.clear()  # 粗暴防膨胀：512 个 (user,repo) 组合已远超真实用量
    _ci_cache[cache_key] = (now, payload)
    return payload

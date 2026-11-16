"""Non-inference API-key validation. No management credentials or paid probes."""
from __future__ import annotations

from typing import Any, cast
import httpx

from .proxy_config import get_proxy_url

API_KEY_URL = "https://api.x.ai/v1/api-key"


async def check_api_key(key: str) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "tested": "auth_only", "inference_tested": False,
                              "billable_inference": False, "model_access": "unknown"}
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, proxy=get_proxy_url() or None,
                                      trust_env=False) as client:
            response = await client.get(API_KEY_URL, headers={"Authorization": "Bearer " + key})
        if response.status_code != 200:
            result.update(error_code="auth_rejected" if response.status_code in (401, 403) else "check_unavailable",
                          message="密钥鉴权未通过，请检查 xAI Console 中的 Key。" if response.status_code in (401, 403)
                          else "暂时无法检查 xAI 密钥，请稍后重试；未发送推理请求。")
            return result
        value: Any = response.json()
        if not isinstance(value, dict):
            raise ValueError()
        info = cast(dict[str, Any], value)
        if any(info.get(flag) is True for flag in ("api_key_blocked", "api_key_disabled", "team_blocked")):
            result.update(error_code="key_disabled", message="此 Key 或所属团队已被禁用/封锁，请到 xAI Console 检查。")
            return result
        acl = info.get("acls")
        if isinstance(acl, list):
            grants = {v for v in cast(list[Any], acl) if isinstance(v, str)}
            result["model_access"] = "allowed" if grants & {"api-key:model:*", "api-key:model:grok-4.7"} else "denied"
            endpoint_allowed = bool(grants & {"api-key:endpoint:*", "api-key:endpoint:chat", "api-key:endpoint:responses"})
            if result["model_access"] == "denied" or not endpoint_allowed:
                result.update(error_code="permission_denied", message="密钥有效，但未检测到 Grok 4.7 和推理端点权限；请在 xAI Console 检查 ACL。")
                return result
        result.update(ok=True, message="密钥鉴权通过，尚未执行检索测试；不代表余额充足或检索功能已验证。")
    except (httpx.HTTPError, ValueError, TypeError):
        result.update(error_code="check_unavailable", message="暂时无法检查 xAI 密钥，请稍后重试；未发送推理请求。")
    return result

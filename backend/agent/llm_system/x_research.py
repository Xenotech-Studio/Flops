"""Product policy for the user's X research binding, never a main-chat model."""
from __future__ import annotations

import re
from datetime import date
from typing import Any, cast

from fastapi import HTTPException

from . import data, user_provider_keys
from .model_identity import make_model_id, market_id_of, owner_of

PURPOSE = "x_research"
PROVIDER = "xai"
MARKET_MODEL = "xai/grok-4.7"
SETTINGS_PATH = "设置 → 添加订阅 → Grok / xAI → 配置 API Key 并启用 X 检索"


def is_research_model(model: str) -> bool:
    # This release has one dedicated direct-xAI binding. OpenRouter Grok is unrelated.
    return market_id_of(model).startswith("xai/")


def reject_chat_use(model: str) -> None:
    if is_research_model(model):
        raise HTTPException(403, "该 xAI 配置仅用于 X 信息研究 subagent，不能用于主聊天或普通能力测试。")


def get_config(user_id: str) -> dict[str, Any]:
    saved = data.read_specialist_config(user_id, PURPOSE)
    status = data.encrypted_provider_status(user_id, PROVIDER)
    configured = status["configured"] is True
    enabled = configured and saved.get("enabled") is True
    return {"purpose": PURPOSE, "provider": PROVIDER, "agent_type": "grok", "configured": configured,
            "enabled": enabled, "state": "enabled" if enabled else "disabled" if configured else "needs_key",
            "model": make_model_id(user_id, MARKET_MODEL), "limits_enforced": False,
            # Deprecated public fields: null means no Flops cap, never an omitted default.
            "limits": {"max_turns": None, "max_output_tokens": None, "timeout_seconds": None}}


def save_config(user_id: str, request: dict[str, Any]) -> dict[str, Any]:
    if request.get("purpose") != PURPOSE or not isinstance(request.get("enabled"), bool):
        raise HTTPException(400, "需要 purpose=x_research 和布尔 enabled。")
    if set(request) - {"purpose", "enabled", "model", "limits"}:
        raise HTTPException(400, "未知专项配置参数。")
    current = get_config(user_id)
    if request.get("model", current["model"]) != current["model"]:
        raise HTTPException(400, "该模型不在本人的 X 研究目录中。")
    if request["enabled"] and not user_provider_keys.get_user_provider_key(user_id, PROVIDER):
        raise HTTPException(400, f"请先配置可解密的专用 API Key：{SETTINGS_PATH}。")
    # Old clients/records may carry limits (including 0/null). Ignore them without
    # migrating credentials or reactivating a cap when the user saves/enables.
    saved = data.read_specialist_config(user_id, PURPOSE)
    data.write_specialist_config(user_id, PURPOSE, {**saved, "enabled": request["enabled"]})
    return get_config(user_id)


def require_enabled(user_id: str, model: str | None = None) -> dict[str, Any]:
    config = get_config(user_id)
    if model is not None and (owner_of(model) != user_id or model != config["model"]):
        raise HTTPException(403, "只能使用本人 X 研究配置中的模型。")
    if not config["enabled"]:
        raise HTTPException(403, f"X 信息研究尚未启用。请打开 {SETTINGS_PATH}；调用费用计入对应 xAI API 团队。")
    return config


def search_options(raw: Any, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = dict(previous or {"enable_image_understanding": False, "enable_video_understanding": False})
    if raw is None:
        return result
    if not isinstance(raw, dict):
        raise HTTPException(400, "search_options 必须是对象。")
    values = cast(dict[str, Any], raw)
    allowed = {"allowed_x_handles", "excluded_x_handles", "from_date", "to_date",
               "enable_image_understanding", "enable_video_understanding"}
    if set(values) - allowed:
        raise HTTPException(400, "未知 X 搜索参数。")
    for key, value in values.items():
        if key.endswith("_x_handles"):
            if not isinstance(value, list) or len(cast(list[Any], value)) > 20:
                raise HTTPException(400, "账号列表最多 20 个。")
            handles: list[str] = []
            for handle in cast(list[Any], value):
                if not isinstance(handle, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle):
                    raise HTTPException(400, "X 账号须为不含 @ 的有效 handle。")
                if handle not in handles:
                    handles.append(handle)
            result[key] = handles
        elif key.endswith("_date"):
            try:
                if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError()
                date.fromisoformat(value)
            except ValueError:
                raise HTTPException(400, "日期须为 YYYY-MM-DD（UTC，起始包含、结束不包含）。") from None
            result[key] = value
        else:
            if not isinstance(value, bool):
                raise HTTPException(400, "图片/视频理解开关须为布尔值。")
            result[key] = value
    if result.get("allowed_x_handles") and result.get("excluded_x_handles"):
        raise HTTPException(400, "allowed_x_handles 与 excluded_x_handles 不能同时设置。")
    if result.get("from_date") and result.get("to_date") and result["from_date"] >= result["to_date"]:
        raise HTTPException(400, "结束日期必须晚于起始日期（UTC 结束日不包含）。")
    return {k: v for k, v in result.items() if v != []}

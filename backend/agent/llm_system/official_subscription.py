"""
官方订阅（``flops_official`` owner）：用后台服务器配置的订阅 key 支撑的一组精选模型，
仅对「订阅组成员」按档位可见可用。

档位（tier）：
- ``none``：未订阅。
- ``shareholder`` 股东订阅：早期用户的免费订阅，含 deepseek v4 pro/flash + qwen3.6-plus。
- ``founder`` 创始人订阅：更高档，在股东基础上追加 openrouter Opus 4.6 / 4.8。

成员管理（当前）：admin 手动设档位，存 Redis ``official_subscription:{user_id}`` → JSON 对象
``{"tier": "shareholder"|"founder", "active": true, "updated_at": int, "source": "admin"}``。
存对象为将来按订单/付费自动管理留扩展位。兼容历史的裸 ``{"active": true}``（无 tier）→ 视为股东。

套餐清单：按档位取 market_id（运行时套 ``flops_official:`` owner）。往某档加模型改对应表即可。
"""
from __future__ import annotations

from infra import redis_clients
import json
import time
from typing import Any, Dict, List, cast


TIER_NONE = "none"
TIER_SHAREHOLDER = "shareholder"
TIER_FOUNDER = "founder"

TIER_LABELS = {TIER_SHAREHOLDER: "股东订阅", TIER_FOUNDER: "创始人订阅"}

# 股东订阅包含的市面模型
SHAREHOLDER_PACKAGE_MARKET_IDS: List[str] = [
    "deepseek/deepseek-v4-pro",
    "deepseek/deepseek-flash",
    "dashscope/qwen3.6-plus",
]
# 创始人订阅在股东基础上追加（openrouter 路由，走后台 openrouter key）
FOUNDER_EXTRA_MARKET_IDS: List[str] = [
    "openrouter/anthropic/claude-opus-4.6",
    "openrouter/anthropic/claude-opus-4.8",
    "kimicode/k3",
]
FOUNDER_PACKAGE_MARKET_IDS: List[str] = SHAREHOLDER_PACKAGE_MARKET_IDS + FOUNDER_EXTRA_MARKET_IDS

# 订阅用户未显式选过模型时，优先默认这个套餐模型（market_id）。
PREFERRED_DEFAULT_MARKET_ID: str = "deepseek/deepseek-v4-pro"


def _redis():
    return redis_clients.redis_client_user


def subscription_key(user_id: str) -> str:
    return f"official_subscription:{user_id}"


def package_market_ids_for_tier(tier: str) -> List[str]:
    if tier == TIER_FOUNDER:
        return list(FOUNDER_PACKAGE_MARKET_IDS)
    if tier == TIER_SHAREHOLDER:
        return list(SHAREHOLDER_PACKAGE_MARKET_IDS)
    return []


def tier_label(tier: str) -> str:
    return TIER_LABELS.get(tier, "")


def get_user_tier(user_id: str) -> str:
    """该用户的订阅档位：none / shareholder / founder。兼容历史裸 active=True → 股东。"""
    uid = (user_id or "").strip()
    if not uid:
        return TIER_NONE
    r = _redis()
    if r is None:
        return TIER_NONE
    return parse_subscription_tier(r.get(subscription_key(uid)))


def parse_subscription_tier(raw: Any) -> str:
    """Interpret a stored official subscription record, including historical records."""
    if not raw:
        return TIER_NONE
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return TIER_NONE
    if isinstance(data, dict):
        data = cast(Dict[str, Any], data)
        tier = str(data.get("tier") or "").strip()
        if tier in (TIER_SHAREHOLDER, TIER_FOUNDER):
            return tier
        if data.get("active"):
            return TIER_SHAREHOLDER  # 历史无 tier 的订阅 → 股东
        return TIER_NONE
    return TIER_SHAREHOLDER if data else TIER_NONE


def is_subscribed(user_id: str) -> bool:
    return get_user_tier(user_id) != TIER_NONE


def get_user_package_market_ids(user_id: str) -> List[str]:
    return package_market_ids_for_tier(get_user_tier(user_id))


def set_subscription_tier(user_id: str, tier: str, source: str = "admin") -> Dict[str, Any]:
    """设置订阅档位（admin 用）。tier 非法或 none 即清除订阅。返回写入/清除后的记录。"""
    uid = (user_id or "").strip()
    if not uid:
        return {"tier": TIER_NONE, "active": False}
    t = (tier or "").strip()
    if t not in (TIER_SHAREHOLDER, TIER_FOUNDER):
        t = TIER_NONE
    r = _redis()
    if t == TIER_NONE:
        if r is not None:
            r.delete(subscription_key(uid))
        return {"tier": TIER_NONE, "active": False}
    rec = {"active": True, "tier": t, "updated_at": int(time.time()), "source": source}
    if r is not None:
        r.set(subscription_key(uid), json.dumps(rec, ensure_ascii=False).encode("utf-8"))
    return rec


# --- 兼容旧调用 ---
def set_subscribed(user_id: str, active: bool, source: str = "admin") -> Dict[str, Any]:
    """旧布尔接口：True → 股东档；False → 取消。"""
    return set_subscription_tier(user_id, TIER_SHAREHOLDER if active else TIER_NONE, source=source)


__all__ = [
    "FOUNDER_PACKAGE_MARKET_IDS",
    "PREFERRED_DEFAULT_MARKET_ID",
    "SHAREHOLDER_PACKAGE_MARKET_IDS",
    "TIER_FOUNDER",
    "TIER_LABELS",
    "TIER_NONE",
    "TIER_SHAREHOLDER",
    "get_user_package_market_ids",
    "get_user_tier",
    "is_subscribed",
    "package_market_ids_for_tier",
    "parse_subscription_tier",
    "set_subscribed",
    "set_subscription_tier",
    "subscription_key",
    "tier_label",
]

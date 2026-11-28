"""Live subscription-to-entitlement configuration in the user Redis database."""
from __future__ import annotations

import json
from typing import Any, cast

from redis.exceptions import RedisError, WatchError

from infra import redis_clients
from infra.redis_types import SyncRedisLike
from .official_subscription import TIER_LABELS, parse_subscription_tier, subscription_key

MEMBER_PROXY = "member_proxy"
ENTITLEMENT_LABELS = {MEMBER_PROXY: "会员代理"}
MAPPING_KEY = "user_entitlements:subscription_mapping:v1"


class EntitlementConfigurationError(Exception):
    """The authoritative policy is missing, invalid, or unreachable."""


def _client() -> SyncRedisLike:
    client = redis_clients.redis_client_user
    if client is None:
        raise EntitlementConfigurationError("User Redis unavailable")
    return client


def _decode_mapping(raw: Any) -> dict[str, list[str]]:
    try:
        mapping: object = json.loads(raw)
    except (TypeError, ValueError, RecursionError) as exc:
        raise EntitlementConfigurationError("Invalid or missing subscription entitlement mapping") from exc
    if not isinstance(mapping, dict) or mapping.keys() != TIER_LABELS.keys():
        raise EntitlementConfigurationError("Invalid subscription entitlement mapping")
    result: dict[str, list[str]] = {}
    for tier, values in cast(dict[str, object], mapping).items():
        if not isinstance(values, list):
            raise EntitlementConfigurationError("Invalid subscription entitlement mapping")
        entitlements: set[str] = set()
        for value in cast(list[object], values):
            if not isinstance(value, str) or value not in ENTITLEMENT_LABELS:
                raise EntitlementConfigurationError("Invalid subscription entitlement mapping")
            entitlements.add(value)
        result[tier] = sorted(entitlements)
    return result


def get_subscription_mapping() -> dict[str, list[str]]:
    try:
        return _decode_mapping(_client().get(MAPPING_KEY))
    except RedisError as exc:
        raise EntitlementConfigurationError("Unable to read subscription entitlement mapping") from exc


def set_subscription_entitlements(tier: str, entitlements: list[str]) -> dict[str, list[str]]:
    if tier not in TIER_LABELS or any(value not in ENTITLEMENT_LABELS for value in entitlements):
        raise ValueError("Unknown subscription tier or entitlement")
    for _ in range(3):
        try:
            with _client().pipeline() as pipe:
                pipe.watch(MAPPING_KEY)
                mapping = _decode_mapping(pipe.get(MAPPING_KEY))
                mapping[tier] = sorted(set(entitlements))
                pipe.multi()
                pipe.set(MAPPING_KEY, json.dumps(mapping))
                pipe.execute()
                return mapping
        except WatchError:
            continue
        except RedisError as exc:
            raise EntitlementConfigurationError("Unable to update subscription entitlement mapping") from exc
    raise EntitlementConfigurationError("Subscription entitlement mapping changed concurrently")


def get_user_entitlements(user_id: str) -> list[str]:
    uid = user_id.strip()
    if not uid:
        return []
    try:
        raw_mapping, raw_subscription = _client().mget([MAPPING_KEY, subscription_key(uid)])
    except RedisError as exc:
        raise EntitlementConfigurationError("Unable to read user entitlements") from exc
    mapping = _decode_mapping(raw_mapping)
    return mapping.get(parse_subscription_tier(raw_subscription), [])


def has_entitlement(user_id: str, entitlement: str) -> bool:
    return entitlement in get_user_entitlements(user_id)

"""对话凭证：沿用 K_current 加密的 map；引用只授予 read，旧授权兼容 read/send。"""
from __future__ import annotations

import base64
import json
from typing import Any, cast

from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt
from .data import conversation as conversation_data

GRANT_FIELDS = conversation_data.CONVERSATION_GRANT_FIELDS


def encrypt_value(value: Any, key: bytes) -> str:
    return base64.b64encode(aes_gcm_encrypt(json.dumps(value, ensure_ascii=False).encode(), key)).decode("ascii")


def decrypt_value(ciphertext: str, key: bytes) -> Any:
    return json.loads(aes_gcm_decrypt(base64.b64decode(ciphertext, validate=True), key).decode())


def credential_map(meta: dict[str, Any], key: bytes, field: str = "authorized_conversations") -> dict[str, str]:
    ct = meta.get(field + "_ciphertext")
    if not ct:
        return {}
    value = decrypt_value(str(ct), key)
    if not isinstance(value, dict):
        raise ValueError("Invalid credential map")
    result = cast(dict[str, Any], value)
    if any(not isinstance(v, str) for v in result.values()):
        raise ValueError("Invalid credential map")
    return cast(dict[str, str], result)


def grant_key(meta: dict[str, Any], key: bytes, target: str, scope: str = "read") -> bytes | None:
    keys = credential_map(meta, key)
    if target not in keys:
        return None
    scopes = meta.get("authorized_conversation_scopes", {})
    if not isinstance(scopes, dict):
        raise ValueError("Invalid credential scopes")
    # 无 scope 的历史授权保持既有语义；所有新引用都必须有显式 read。
    allowed = cast(dict[str, Any], scopes).get(target, ["read", "send"])
    if not isinstance(allowed, list) or scope not in allowed:
        return None
    value = base64.b64decode(keys[target], validate=True)
    if len(value) != 32:
        raise ValueError("Invalid credential key")
    return value


def sqlite_grant_fields(user_id: str, conversation_id: str) -> dict[str, Any]:
    """Read ONLY the grant fields directly from SQLite via json_extract (no full meta_json parse or Redis GET)."""
    from infra.sqlite import get_conn

    extracts = ", ".join(f"json_extract(meta_json, '$.{f}')" for f in GRANT_FIELDS)
    row = get_conn().execute(
        f"SELECT user_id, {extracts} FROM conversations WHERE id = ?",
        (conversation_id,),
    ).fetchone()
    if row is None or row[0] != user_id:
        return {}
    out: dict[str, Any] = {}
    for idx, field in enumerate(GRANT_FIELDS):
        val = row[1 + idx]
        if val is None:
            continue
        if isinstance(val, str) and (val.startswith("{") or val.startswith("[")):
            try:
                out[field] = json.loads(val)
                continue
            except ValueError:
                pass
        out[field] = val
    return out


def authoritative_meta(r: Any, user_id: str, conversation_id: str) -> dict[str, Any]:
    """授权字段只信 SQLite；其它运行态字段仍取根 key。"""
    raw = r.get(f"conversation:{user_id}:{conversation_id}")
    meta: dict[str, Any] = json.loads(raw) if raw else {}
    row = conversation_data.get_conversation(conversation_id)
    if row is not None:
        if row.get("user_id") != user_id:
            return {}
        stored = cast(dict[str, Any], row.get("meta") or {})
        for field in GRANT_FIELDS:
            if field in stored:
                meta[field] = stored[field]
            else:
                meta.pop(field, None)
    return meta


def persist_grants(
    r: Any, user_id: str, current: str, current_key: bytes,
    targets: dict[str, bytes], *, scope: str = "read",
    granularity: dict[str, str] | None = None,
) -> dict[str, Any]:
    """一次事务合并，随后镜像到根 key。读不动旧 map 则整批拒绝。"""
    if not targets:
        return {}
    if scope not in ("read", "send") or len(current_key) != 32:
        raise ValueError("Invalid grant")

    def update(meta: dict[str, Any]) -> dict[str, Any]:
        keys = credential_map(meta, current_key)
        raw_scopes = meta.get("authorized_conversation_scopes", {})
        if not isinstance(raw_scopes, dict):
            raise ValueError("Invalid credential scopes")
        scopes = dict(cast(dict[str, Any], raw_scopes))
        raw_gran = meta.get("authorized_conversation_granularity", {})
        if raw_gran is not None and not isinstance(raw_gran, dict):
            raise ValueError("Invalid credential granularity")
        gran_map: dict[str, str] = {
            str(k): str(v) for k, v in cast(dict[str, Any], raw_gran or {}).items()
            if str(v) in ("full", "message")
        }
        for target, key in targets.items():
            if len(key) != 32:
                raise ValueError("Invalid target key")
            old = scopes.get(target, ["read", "send"] if target in keys else [])
            if not isinstance(old, list) or any(s not in ("read", "send") for s in cast(list[Any], old)):
                raise ValueError("Invalid credential scopes")
            scopes[target] = sorted(set(cast(list[str], old)) | {"read", scope})
            keys[target] = base64.b64encode(key).decode("ascii")
            # 显式完整对话授权（scope="send"）始终为 full；引用由调用方声明 full / message，单调升级。
            req_g = "full" if scope == "send" else (
                str((granularity or {}).get(target) or "full")
            )
            if req_g not in ("full", "message"):
                raise ValueError("Invalid credential granularity")
            prev_g = gran_map.get(target)
            if prev_g == "full" or req_g == "full" or "send" in scopes[target]:
                gran_map[target] = "full"
            else:
                gran_map[target] = "message"
        return {
            "authorized_conversations_ciphertext": encrypt_value(keys, current_key),
            "authorized_conversations": "[encrypted authorized_conversations]",
            "authorized_conversation_scopes": scopes,
            "authorized_conversation_granularity": gran_map,
        }

    patch = conversation_data.update_conversation_grants(current, user_id, update)
    # 根 key 是镜像；CAS 防止覆盖其它写者刚写入的运行态。授权读取始终回到 SQLite。
    from redis.exceptions import WatchError
    root = f"conversation:{user_id}:{current}"
    for _ in range(8):
        try:
            with r.pipeline() as pipe:
                pipe.watch(root)
                raw = pipe.get(root)
                if not raw:
                    raise ValueError("Conversation not found")
                meta = cast(dict[str, Any], json.loads(raw))
                # 并发授权可能已落库，镜像事务后的最新版本，不能回写本次旧 patch。
                row = conversation_data.get_conversation(current)
                if row is None:
                    raise ValueError("Conversation not found")
                stored = cast(dict[str, Any], row.get("meta") or {})
                patch = {f: stored[f] for f in GRANT_FIELDS if f in stored}
                meta.update(patch)
                pipe.multi()
                pipe.set(root, json.dumps(meta, ensure_ascii=False))
                pipe.delete(f"conv:{current}")
                pipe.execute()
                return patch
        except WatchError:
            continue
    raise RuntimeError("Credential mirror busy")


def fork_reference_grants(
    meta: dict[str, Any], messages: list[dict[str, Any]], source_id: str,
    parent_key: bytes, child_key: bytes,
) -> dict[str, Any]:
    """仅为保留下来的 Ref 换钥，目标身份不变，所有继承授权降为 read。"""
    targets: set[str] = set()
    target_granularity: dict[str, str] = {}
    for message in messages:
        metadata = cast(dict[str, Any], message.get("metadata") or {})
        for ref in cast(list[dict[str, Any]], metadata.get("flops_refs") or []):
            kind = ref.get("kind")
            if kind not in ("conversation_full", "conversation_message"):
                continue
            source = cast(dict[str, Any], ref.get("source") or {})
            if source.get("encrypted") and source.get("conversation_id"):
                tcid = str(source["conversation_id"])
                targets.add(tcid)
                if kind == "conversation_full":
                    target_granularity[tcid] = "full"
                else:
                    target_granularity.setdefault(tcid, "message")
    if not targets:
        return {}
    # Decrypt parent credential maps ONCE outside the target loop instead of O(|targets|) times.
    auth_keys = credential_map(meta, parent_key, "authorized_conversations")
    raw_scopes = meta.get("authorized_conversation_scopes")
    if raw_scopes is not None and not isinstance(raw_scopes, dict):
        raise ValueError("Invalid credential scopes")
    scopes_map: dict[str, Any] = cast(dict[str, Any], raw_scopes) if isinstance(raw_scopes, dict) else {}
    children_map: dict[str, str] | None = None
    keys: dict[str, str] = {}
    for target in targets:
        key: bytes | None = None
        if target == source_id:
            key = parent_key
        elif target in auth_keys:
            allowed = scopes_map.get(target, ["read", "send"])
            if isinstance(allowed, list) and "read" in allowed:
                val = base64.b64decode(auth_keys[target], validate=True)
                if len(val) != 32:
                    raise ValueError("Invalid credential key")
                key = val
        if key is None:
            if children_map is None:
                children_map = credential_map(meta, parent_key, "subagent_children")
            value = children_map.get(target)
            if value:
                key = base64.b64decode(value, validate=True)
        # 原 Ref 已失效时保留指针的失效态；不猜密钥，也不携带不可解的父密文。
        if key is not None:
            keys[target] = base64.b64encode(key).decode("ascii")
    if not keys:
        return {}
    return {"authorized_conversations_ciphertext": encrypt_value(keys, child_key),
            "authorized_conversations": "[encrypted authorized_conversations]",
            "authorized_conversation_scopes": {target: ["read"] for target in keys},
            "authorized_conversation_granularity": {
                target: target_granularity.get(target, "message") for target in keys
            }}

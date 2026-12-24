"""对话凭证：沿用 K_current 加密的 map；引用只授予 read，旧授权兼容 read/send。"""
from __future__ import annotations

import base64
import json
from typing import Any, Iterable, cast

from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt
from .data import conversation as conversation_data
from .data import deletions as deletion_data

GRANT_FIELDS = conversation_data.CONVERSATION_GRANT_FIELDS


def _normalize_id_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in cast(list[Any], raw):
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    out.sort()
    return out


def _mirror_grant_fields_to_redis(r: Any, user_id: str, current: str) -> dict[str, Any]:
    """将 SQLite 中最新的授权字段镜像到 Redis 根 key（CAS 避免覆盖并发写入的运行态）。"""
    row = conversation_data.get_conversation(current)
    if row is None or row.get("user_id") != user_id:
        raise ValueError("Conversation not found")
    stored = cast(dict[str, Any], row.get("meta") or {})
    patch = {f: stored[f] for f in GRANT_FIELDS if f in stored}
    if r is None:
        return patch
    from redis.exceptions import WatchError

    root = f"conversation:{user_id}:{current}"
    for _ in range(8):
        try:
            with r.pipeline() as pipe:
                pipe.watch(root)
                raw = pipe.get(root)
                if not raw:
                    pipe.unwatch()
                    return patch
                meta = cast(dict[str, Any], json.loads(raw))
                row_latest = conversation_data.get_conversation(current)
                if row_latest is None or row_latest.get("user_id") != user_id:
                    raise ValueError("Conversation not found")
                stored_latest = cast(dict[str, Any], row_latest.get("meta") or {})
                patch = {f: stored_latest[f] for f in GRANT_FIELDS if f in stored_latest}
                for f in GRANT_FIELDS:
                    if f in patch:
                        meta[f] = patch[f]
                    else:
                        meta.pop(f, None)
                pipe.multi()
                pipe.set(root, json.dumps(meta, ensure_ascii=False))
                pipe.delete(f"conv:{current}")
                pipe.execute()
                return patch
        except WatchError:
            continue
    raise RuntimeError("Credential mirror busy")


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
        draft_grants = set(_normalize_id_list(meta.get("draft_visibility_grants")))
        draft_revoked = set(_normalize_id_list(meta.get("draft_visibility_revoked")))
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
            # 当用户授权完整访问其他对话时，顺带追加对该对话草稿区的独立可见授权（同时清除历史撤销记录，支持再次授予）。
            if target != current and (scope == "send" or req_g == "full"):
                draft_grants.add(target)
                draft_revoked.discard(target)
        return {
            "authorized_conversations_ciphertext": encrypt_value(keys, current_key),
            "authorized_conversations": "[encrypted authorized_conversations]",
            "authorized_conversation_scopes": scopes,
            "authorized_conversation_granularity": gran_map,
            "draft_visibility_grants": sorted(draft_grants),
            "draft_visibility_revoked": sorted(draft_revoked),
        }

    conversation_data.update_conversation_grants(current, user_id, update)
    return _mirror_grant_fields_to_redis(r, user_id, current)


def grant_draft_visibility(
    r: Any,
    user_id: str,
    current: str,
    targets: Iterable[str],
) -> dict[str, Any]:
    """独立追加（或再次授予）对目标对话草稿区的可见授权；幂等，不动对话内容访问授权。"""
    uid = (user_id or "").strip()
    cur = (current or "").strip()
    if not uid or not cur:
        raise ValueError("Invalid conversation identity")
    valid_targets: list[str] = []
    seen: set[str] = set()
    for raw_t in targets:
        tid = str(raw_t or "").strip()
        if not tid or tid == cur or tid in seen:
            continue
        trow = conversation_data.get_conversation(tid)
        if trow is None or str(trow.get("user_id") or "") != uid:
            continue
        seen.add(tid)
        valid_targets.append(tid)
    if not valid_targets:
        return {}

    def update(meta: dict[str, Any]) -> dict[str, Any]:
        grants = set(_normalize_id_list(meta.get("draft_visibility_grants")))
        revoked = set(_normalize_id_list(meta.get("draft_visibility_revoked")))
        for tid in valid_targets:
            grants.add(tid)
            revoked.discard(tid)
        return {
            "draft_visibility_grants": sorted(grants),
            "draft_visibility_revoked": sorted(revoked),
        }

    conversation_data.update_conversation_grants(cur, uid, update)
    return _mirror_grant_fields_to_redis(r, uid, cur)


def revoke_draft_visibility(
    r: Any,
    user_id: str,
    current: str,
    target: str,
) -> dict[str, Any]:
    """独立移除对目标对话草稿区的可见授权：仅改草稿区可见状态，绝不撤销对话内容访问授权或其他权限。"""
    uid = (user_id or "").strip()
    cur = (current or "").strip()
    tid = (target or "").strip()
    if not uid or not cur or not tid or tid == cur:
        raise ValueError("Invalid draft visibility revoke target")

    removed_flag = False

    def update(meta: dict[str, Any]) -> dict[str, Any]:
        nonlocal removed_flag
        grants = set(_normalize_id_list(meta.get("draft_visibility_grants")))
        revoked = set(_normalize_id_list(meta.get("draft_visibility_revoked")))
        was_explicit = tid in grants
        was_already_revoked = tid in revoked
        grants.discard(tid)
        revoked.add(tid)
        removed_flag = was_explicit or not was_already_revoked
        return {
            "draft_visibility_grants": sorted(grants),
            "draft_visibility_revoked": sorted(revoked),
        }

    conversation_data.update_conversation_grants(cur, uid, update)
    patch = _mirror_grant_fields_to_redis(r, uid, cur)
    return {
        "removed": removed_flag,
        "draft_visibility_grants": _normalize_id_list(patch.get("draft_visibility_grants")),
        "draft_visibility_revoked": _normalize_id_list(patch.get("draft_visibility_revoked")),
    }


def _iter_spawned_child_ids(user_id: str, current: str) -> list[str]:
    """从 SQLite 查询由 `current` 派生的同用户子对话 ID（用于历史派生关系的草稿可见迁移）。"""
    from infra.sqlite import get_conn

    try:
        rows = get_conn().execute(
            "SELECT id FROM conversations WHERE user_id = ? "
            "AND json_extract(meta_json, '$.subagent_spawner_conversation_id') = ?",
            (user_id, current),
        ).fetchall()
    except Exception:
        return []
    out: list[str] = []
    for row in rows:
        cid = str(row[0] or "").strip()
        if cid and cid != current:
            out.append(cid)
    return out


def _historical_full_grant_targets(
    user_id: str,
    current: str,
    meta: dict[str, Any],
    *,
    current_key: bytes | None = None,
) -> set[str]:
    """兼容历史已授对话访问权限：未显式移除的历史完整对话授权与原生派生子对话自动迁移为草稿可见。"""
    migrated: set[str] = set()
    raw_scopes = meta.get("authorized_conversation_scopes")
    scopes_map: dict[str, Any] = cast(dict[str, Any], raw_scopes) if isinstance(raw_scopes, dict) else {}
    raw_gran = meta.get("authorized_conversation_granularity")
    gran_map: dict[str, Any] = cast(dict[str, Any], raw_gran) if isinstance(raw_gran, dict) else {}

    for tid, allowed in scopes_map.items():
        ts = str(tid or "").strip()
        if not ts or ts == current:
            continue
        if isinstance(allowed, list) and "send" in cast(list[Any], allowed):
            migrated.add(ts)
        elif str(gran_map.get(ts) or "") == "full":
            migrated.add(ts)

    for tid, gval in gran_map.items():
        ts = str(tid or "").strip()
        if ts and ts != current and str(gval or "") == "full":
            migrated.add(ts)

    for cid in _iter_spawned_child_ids(user_id, current):
        migrated.add(cid)

    # 兼容最早一批未写 scopes 字段的历史 encrypted authorized_conversations 授权（需有效 current_key 才能解 map）
    if current_key is not None and len(current_key) == 32:
        try:
            keys_map = credential_map(meta, current_key)
        except Exception:
            keys_map = {}
        for tid in keys_map.keys():
            ts = str(tid or "").strip()
            if not ts or ts == current:
                continue
            if ts not in scopes_map:
                migrated.add(ts)
        try:
            children_map = credential_map(meta, current_key, "subagent_children")
        except Exception:
            children_map = {}
        for tid in children_map.keys():
            ts = str(tid or "").strip()
            if ts and ts != current:
                migrated.add(ts)

    return migrated


def is_draft_visibility_granted(
    r: Any,
    user_id: str,
    current: str,
    target: str,
    *,
    current_key: bytes | None = None,
    meta: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """判定 `current` 对另一对话 `target` 是否具备有效的草稿区可见授权（仅控制树与侧栏可见性）。"""
    uid = (user_id or "").strip()
    cur = (current or "").strip()
    tgt = (target or "").strip()
    if not uid or not cur or not tgt:
        return False, "missing_identity"

    try:
        trow = conversation_data.get_conversation(tgt)
    except Exception:
        return False, "target_lookup_failed"
    if trow is None or str(trow.get("user_id") or "") != uid:
        return False, "target_conversation_unavailable"
    if deletion_data.is_conversation_deleting(tgt, user_id=uid):
        return False, "target_conversation_deleting"

    if tgt == cur:
        return True, "self_session"

    if meta is None:
        meta = authoritative_meta(r, uid, cur) if r is not None else sqlite_grant_fields(uid, cur)

    revoked = set(_normalize_id_list(meta.get("draft_visibility_revoked")))
    if tgt in revoked:
        return False, "draft_visibility_revoked"

    explicit = set(_normalize_id_list(meta.get("draft_visibility_grants")))
    if tgt in explicit:
        return True, "explicit_draft_visibility"

    # 历史授权兼容迁移（不会覆盖已写入 draft_visibility_revoked 的手动撤销）
    migrated = _historical_full_grant_targets(uid, cur, meta, current_key=current_key)
    if tgt in migrated:
        return True, "migrated_historical_grant"

    return False, "no_draft_visibility_grant"


def list_draft_visibility_targets(
    r: Any,
    user_id: str,
    current: str,
    *,
    current_key: bytes | None = None,
) -> list[dict[str, Any]]:
    """列出 `current` 当前所有有效的他对话草稿区可见授权（自动过滤已删除或非同用户目标）。"""
    uid = (user_id or "").strip()
    cur = (current or "").strip()
    if not uid or not cur:
        return []
    meta = authoritative_meta(r, uid, cur) if r is not None else sqlite_grant_fields(uid, cur)
    revoked = set(_normalize_id_list(meta.get("draft_visibility_revoked")))
    explicit = set(_normalize_id_list(meta.get("draft_visibility_grants")))
    migrated = _historical_full_grant_targets(uid, cur, meta, current_key=current_key)

    deleting_ids = deletion_data.list_deleting_conversation_ids(uid)
    candidate_ids = sorted((explicit | migrated) - revoked - deleting_ids - {cur})
    out: list[dict[str, Any]] = []
    for tid in candidate_ids:
        trow = conversation_data.get_conversation(tid)
        if trow is None or str(trow.get("user_id") or "") != uid:
            continue
        is_enc = bool(trow.get("encrypted"))
        title: str | None = None
        if not is_enc:
            raw_t = str(trow.get("title") or "").strip()
            title = raw_t or None
        elif current_key is not None and len(current_key) == 32:
            # 仅当客户端显式提供了当前对话有效 K_conv 且本对话持有目标密钥时才尝试解标题；失败安全回退 None
            ct = trow.get("title_ciphertext")
            if isinstance(ct, str) and ct.strip():
                tkey = None
                try:
                    tkey = grant_key(meta, current_key, tid, scope="read")
                except Exception:
                    tkey = None
                if tkey is None:
                    try:
                        b64_c = credential_map(meta, current_key, "subagent_children").get(tid)
                        if b64_c:
                            cand = base64.b64decode(b64_c, validate=True)
                            if len(cand) == 32:
                                tkey = cand
                    except Exception:
                        tkey = None
                if tkey is not None:
                    try:
                        dec = decrypt_value(ct.strip(), tkey)
                        if isinstance(dec, str) and dec.strip():
                            title = dec.strip()
                    except Exception:
                        title = None
        out.append({
            "conversation_id": tid,
            "title": title,
            "encrypted": is_enc,
            "source": "explicit" if tid in explicit else "migrated",
        })
    return out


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
    parent_revoked = set(_normalize_id_list(meta.get("draft_visibility_revoked")))
    full_targets = sorted(
        t for t in keys
        if target_granularity.get(t, "message") == "full" and t not in parent_revoked
    )
    revoked_targets = sorted(t for t in keys if t in parent_revoked)
    out: dict[str, Any] = {
        "authorized_conversations_ciphertext": encrypt_value(keys, child_key),
        "authorized_conversations": "[encrypted authorized_conversations]",
        "authorized_conversation_scopes": {target: ["read"] for target in keys},
        "authorized_conversation_granularity": {
            target: target_granularity.get(target, "message") for target in keys
        },
    }
    if full_targets:
        out["draft_visibility_grants"] = full_targets
    if revoked_targets:
        out["draft_visibility_revoked"] = revoked_targets
    return out


def fork_draft_visibility_state(
    meta: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    retained_full_targets: Iterable[str] = (),
) -> dict[str, Any]:
    """Fork 时保留父对话的独立草稿区可见授权与手动撤销态，绝不复活父对话已移除的授权。"""
    parent_grants = set(_normalize_id_list(meta.get("draft_visibility_grants")))
    parent_revoked = set(_normalize_id_list(meta.get("draft_visibility_revoked")))
    retained_full: set[str] = {
        str(t).strip() for t in retained_full_targets if str(t or "").strip()
    }
    for message in messages:
        metadata = cast(dict[str, Any], message.get("metadata") or {})
        for ref in cast(list[dict[str, Any]], metadata.get("flops_refs") or []):
            if ref.get("kind") != "conversation_full":
                continue
            source = cast(dict[str, Any], ref.get("source") or {})
            # 加密引用仅由 fork_reference_grants 在换钥成功后经 retained_full_targets 传入，
            # 避免已失效加密引用凭消息指针复活草稿可见授权。
            if source.get("encrypted"):
                continue
            tcid = str(source.get("conversation_id") or "").strip()
            if tcid:
                retained_full.add(tcid)

    child_grants = sorted((parent_grants | retained_full) - parent_revoked)
    child_revoked = sorted(parent_revoked)
    out: dict[str, Any] = {}
    if child_grants:
        out["draft_visibility_grants"] = child_grants
    if child_revoked:
        out["draft_visibility_revoked"] = child_revoked
    return out

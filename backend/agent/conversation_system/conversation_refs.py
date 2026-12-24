"""对话 Ref 的入站与只读解析。只存身份，正文始终读取当前 canonical。"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, cast

from fastapi import HTTPException

from .chatv2_state_impl import ChatV2RunStore
from .conversation_grants import (
    authoritative_meta, credential_map, decrypt_value, grant_draft_visibility,
    grant_key, persist_grants,
)
from .data import conversation as conversation_data, message as message_data
from .data.hybrid_store import get_conv_messages
from .message_crypto import ENCRYPTED_FIELDS
from .request_keys import unwrap_key

KINDS = frozenset(("conversation_full", "conversation_message"))
CREDENTIALS_FIELD = "flops_ref_credentials"
ConversationProjection = Callable[
    [list[dict[str, Any]], Callable[[dict[str, Any]], dict[str, Any]]], dict[str, Any]
]


class RefError(HTTPException):
    def __init__(self, code: str, message: str, status: int = 400):
        self.code = code
        self.message = message
        super().__init__(status_code=status, detail={"code": code, "message": message})


def _identity(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or any(c.isspace() for c in value):
        raise RefError("invalid_ref", "引用缺少有效的身份 ID")
    return value


def normalize_ref(item: dict[str, Any]) -> dict[str, Any]:
    """新 kind 严格校验；source 白名单丢弃任何客户端塞入的凭证/额外正文。"""
    kind = item.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        raise RefError("invalid_ref", "不支持的对话引用类型")
    raw_source = item.get("source")
    if not isinstance(raw_source, dict):
        raise RefError("invalid_ref", "引用缺少 source")
    raw_source = cast(dict[str, Any], raw_source)
    cid = _identity(raw_source.get("conversation_id"))
    source: dict[str, Any] = {"conversation_id": cid, "encrypted": bool(raw_source.get("encrypted"))}
    suffix = ""
    label, mention = "对话", "@对话"
    if kind == "conversation_message":
        role = raw_source.get("message_role")
        if role not in ("user", "assistant"):
            raise RefError("invalid_ref", "消息引用必须指定 user 或 assistant")
        anchor, other = ("msg_id", "run_id") if role == "user" else ("run_id", "msg_id")
        if other in raw_source:
            raise RefError("invalid_ref", "msg_id 与 run_id 不能混用")
        value = _identity(raw_source.get(anchor))
        source.update(message_role=role, **{anchor: value})
        suffix = f":{role}:{value}"
        label, mention = ("用户消息", "@消息") if role == "user" else ("Agent 工作", "@工作")
    elif any(k in raw_source for k in ("msg_id", "run_id", "message_role")):
        raise RefError("invalid_ref", "整个对话引用不能带消息锚")
    try:
        captured_at = int(item.get("captured_at") or 0)
    except (TypeError, ValueError):
        captured_at = 0
    proposed_mention = item.get("mention_text")
    if isinstance(proposed_mention, str) and re.fullmatch(re.escape(mention) + r"(?:\[\d+\])?", proposed_mention):
        mention = proposed_mention
    return {"key": f"{kind}:{cid}{suffix}", "kind": kind, "title": label,
            "content_md": "", "char_count": 0, "captured_at": captured_at,
            "mention_text": mention, "source": source}


def owned_meta(r: Any, user_id: str, cid: str) -> dict[str, Any]:
    row = conversation_data.get_conversation(cid)
    if row is None or row.get("user_id") != user_id:
        raise RefError("conversation_unavailable", "被引用对话已删除或不可访问", 404)
    meta = {**cast(dict[str, Any], row.get("meta") or {}), **{k: v for k, v in row.items() if k != "meta"}}
    raw = r.get(f"conversation:{user_id}:{cid}")
    if raw:
        root = cast(dict[str, Any], json.loads(raw))
        # 加密/归属以 SQLite 为准；运行状态以 Redis 为准。
        for field in ("active_chat_v2_run_id", "pending_user_interaction"):
            meta[field] = root.get(field)
    return meta


def _decrypt_message(message: dict[str, Any], key: bytes | None) -> dict[str, Any]:
    out = dict(message)
    for plain, cipher in ENCRYPTED_FIELDS:
        if out.get(cipher):
            if key is None:
                raise RefError("credential_required", "请重新引用并提供解密凭证", 403)
            try:
                out[plain] = decrypt_value(str(out[cipher]), key)
            except Exception as exc:
                raise RefError("credential_invalid", "引用凭证已失效，请重新引用", 403) from exc
    return out


def _validate_key(meta: dict[str, Any], cid: str, key: bytes | None) -> None:
    if not meta.get("encrypted"):
        return
    if key is None:
        raise RefError("credential_required", "请重新引用并提供解密凭证", 403)
    if len(key) != 32:
        raise RefError("credential_invalid", "引用凭证已失效，请重新引用", 403)
    try:
        if meta.get("title_ciphertext"):
            decrypt_value(str(meta["title_ciphertext"]), key)
            return
        sample_ct = message_data.get_first_ciphertext_in_db(cid)
        if sample_ct:
            decrypt_value(sample_ct, key)
            return
    except Exception as exc:
        raise RefError("credential_invalid", "引用凭证已失效，请重新引用", 403) from exc
    # 空的新对话可能尚无标题/消息密文可校验；沿用客户端首次提供 32 字节 K_conv
    # 的建会话协议。后续出现密文后，每次读取仍会校验密钥，不能返回解密占位符。


def validated_self_key(r: Any, uid: str, cid: str, key: bytes | None) -> bytes | None:
    """Return key only when cid is owned by uid and key decrypts cid's authoritative ciphertext."""
    if key is None or len(key) != 32:
        return None
    try:
        meta = owned_meta(r, uid, cid)
        _validate_key(meta, cid, key)
        return key
    except RefError:
        return None


def target_key(r: Any, uid: str, current: str, target: str, key: bytes | None) -> bytes | None:
    if key is None:
        return None
    if current == target:
        return key
    meta = authoritative_meta(r, uid, current)
    saved = grant_key(meta, key, target)
    if saved is not None:
        return saved
    import base64
    child = credential_map(meta, key, "subagent_children").get(target)
    return base64.b64decode(child, validate=True) if child else None


def _decrypt_title(meta: dict[str, Any], key: bytes | None) -> str | None:
    """Return verified plaintext title for an encrypted conversation, or None if unavailable."""
    if not meta.get("encrypted"):
        plain = str(meta.get("title") or "").strip()
        return plain or None
    if key is None or len(key) != 32:
        return None
    ct = meta.get("title_ciphertext")
    if not ct:
        return None
    try:
        value = decrypt_value(str(ct), key)
    except Exception:
        return None
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned == "[encrypted title]":
        return None
    return cleaned


def _resolved_title(meta: dict[str, Any], key: bytes | None) -> str:
    if not meta.get("encrypted"):
        return str(meta.get("title") or "对话")
    return _decrypt_title(meta, key) or "加密对话"


def resolve_meta_refs(
    r: Any, uid: str, current: str, key: bytes | None, refs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build transient ref views for Agent isMeta formatting without mutating stored refs.

    Encrypted same-user targets with a valid read grant receive their decrypted plaintext
    title and ``_read_authorized=True`` solely for the encrypted isMeta message / LLM wire.
    Missing keys, revoked grants, cross-owner targets, or plaintext current conversations
    fail closed with generic labels and no authorization claim.
    """
    if not refs:
        return []
    out: list[dict[str, Any]] = []
    current_meta: dict[str, Any] | None = None
    current_loaded = False
    for item in refs:
        if item.get("kind") not in KINDS:
            out.append(item)
            continue
        raw_source = item.get("source")
        if not isinstance(raw_source, dict):
            out.append(item)
            continue
        source = dict(cast(dict[str, Any], raw_source))
        cid = str(source.get("conversation_id") or "").strip()
        if not cid:
            out.append(item)
            continue
        try:
            target = owned_meta(r, uid, cid)
        except RefError:
            out.append(item)
            continue
        if not target.get("encrypted"):
            out.append(item)
            continue
        if not current_loaded:
            current_loaded = True
            try:
                current_meta = owned_meta(r, uid, current)
            except RefError:
                current_meta = None
        if current_meta is None or not current_meta.get("encrypted") or key is None or len(key) != 32:
            out.append(item)
            continue
        try:
            _validate_key(current_meta, current, key)
            target_k = target_key(r, uid, current, cid, key)
            _validate_key(target, cid, target_k)
        except Exception:
            out.append(item)
            continue
        plain_title = _decrypt_title(target, target_k)
        if plain_title:
            plain_title = " ".join(plain_title.splitlines()).strip() or None
        label = "对话" if item["kind"] == "conversation_full" else (
            "用户消息" if source.get("message_role") == "user" else "Agent 工作"
        )
        if plain_title:
            display_title = plain_title if item["kind"] == "conversation_full" else f"{plain_title} · {label}"
        else:
            display_title = "加密对话" if item["kind"] == "conversation_full" else f"加密对话中的{label}"
        source["encrypted"] = True
        out.append({**item, "title": display_title, "source": source, "_read_authorized": True})
    return out


def read_ref(
    r: Any, uid: str, ref: dict[str, Any], key: bytes | None, *, include_messages: bool = True,
    conversation_projection: ConversationProjection | None = None,
) -> dict[str, Any]:
    source = dict(cast(dict[str, Any], ref["source"]))
    cid = str(source["conversation_id"])
    meta = owned_meta(r, uid, cid)
    source["encrypted"] = bool(meta.get("encrypted"))
    _validate_key(meta, cid, key)
    title = _resolved_title(meta, key)
    if ref["kind"] == "conversation_full" and include_messages and conversation_projection is not None:
        owned_messages = [message for message in get_conv_messages(cid) if message.get("user_id") == uid]
        projected = conversation_projection(owned_messages, lambda message: _decrypt_message(message, key))
        return {**projected, "success": True, "status": "available", "conversation_id": cid,
                "title": title,
                "encrypted": bool(meta.get("encrypted")), "source": source}
    messages: list[dict[str, Any]] = []
    if ref["kind"] == "conversation_message":
        run_id, msg_id = str(source.get("run_id") or ""), str(source.get("msg_id") or "")
        messages, replaced = message_data.get_reference_anchor(cid, uid, msg_id=msg_id, run_id=run_id)
        if replaced:
            raise RefError("work_replaced" if run_id else "message_replaced",
                           "原工作已被替换" if run_id else "原消息已被移除", 410)
        if not messages:
            raise RefError("anchor_unavailable", "引用的消息或工作已不存在", 404)
        if msg_id and (messages[0].get("role") != "user" or messages[0].get("isMeta") or messages[0].get("kind") == "task_event"):
            raise RefError("invalid_ref", "只能引用已提交的用户消息")
        if run_id:
            state = ChatV2RunStore(r).get_meta(run_id)
            pending = meta.get("pending_user_interaction")
            pending_run = cast(dict[str, Any], pending).get("run_id") if isinstance(pending, dict) else None
            if meta.get("active_chat_v2_run_id") == run_id or pending_run == run_id or (
                state is not None and state.conversation_id == cid and state.user_id == uid and not state.finished_at
            ):
                raise RefError("work_in_progress", "工作尚未完成，请结束后再引用", 409)
            messages = [_decrypt_message(m, key) for m in messages]
            calls: dict[str, list[int]] = {}
            for message in messages:
                for call in cast(list[dict[str, Any]], message.get("tool_calls") or []):
                    if isinstance(call.get("id"), str):
                        calls.setdefault(call["id"], []).append(int(message.get("_msg_index") or 0))
            tool_results = [
                _decrypt_message(m, key)
                for m in message_data.get_reference_tool_results(cid, uid, run_id, calls)
            ]
            messages.extend(tool_results)
            messages.sort(key=lambda m: int(m.get("_msg_index") or 0))
    elif include_messages:
        # MVP 整对话仍沿用尾部读取上限；精确 run 永不偷偷裁剪。
        messages = [message for message in get_conv_messages(cid, tail_limit=100) if message.get("user_id") == uid]
    fields = ("_msg_id", "_msg_index", "role", "run_id", "content", "tool_calls", "tool_call_id")
    visible: list[dict[str, Any]] = []
    already_decrypted = bool(ref["kind"] == "conversation_message" and source.get("run_id"))
    if include_messages:
        for message in messages:
            if message.get("isMeta"):
                continue
            plain = message if already_decrypted else _decrypt_message(message, key)
            visible.append({field: plain[field] for field in fields if plain.get(field) is not None})
    return {"success": True, "status": "available", "conversation_id": cid, "title": title,
            "encrypted": bool(meta.get("encrypted")), "source": source, "messages": visible,
            "returned": len(visible), "message_count": meta.get("message_count", 0),
            "has_older": bool(ref["kind"] == "conversation_full" and messages and int(messages[0].get("_msg_index") or 0) > 0)}


def prepare_refs(
    r: Any, uid: str, current: str, key: bytes | None, refs: list[dict[str, Any]],
    credentials: Any, decrypt_wire: Callable[[bytes], bytes],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """chat、编辑、队列共用：校验全部目标之后才持久化整批凭证。"""
    selected = [ref for ref in refs if ref.get("kind") in KINDS]
    if not selected and (credentials is None or credentials == []):
        return refs, {}
    current_meta = owned_meta(r, uid, current)
    _validate_key(current_meta, current, key)
    if credentials is None:
        credentials = []
    if not isinstance(credentials, list) or len(cast(list[Any], credentials)) > 100:
        raise RefError("invalid_credentials", "flops_ref_credentials 必须是数组（最多 100 项）")
    targets = {str(ref["source"]["conversation_id"]) for ref in selected}
    supplied: dict[str, bytes] = {}
    for entry in cast(list[Any], credentials):
        if not isinstance(entry, dict):
            raise RefError("invalid_credentials", "无效的引用凭证")
        entry = cast(dict[str, Any], entry)
        cid = _identity(entry.get("conversation_id"))
        if cid not in targets or cid in supplied or set(entry) != {"conversation_id", "target_k_conv_wire"}:
            raise RefError("invalid_credentials", "凭证必须唯一且对应本次引用的对话")
        try:
            supplied[cid] = unwrap_key(entry.get("target_k_conv_wire"), label="target_K_conv", decrypt=decrypt_wire)
        except Exception as exc:
            raise RefError("invalid_credentials", "引用凭证解包失败") from exc
    grants: dict[str, bytes] = {}
    granularity: dict[str, str] = {}
    plaintext_full_draft_targets: list[str] = []
    normalized: list[dict[str, Any]] = []
    for ref in refs:
        if ref.get("kind") not in KINDS:
            normalized.append(ref)
            continue
        ref = normalize_ref(ref)
        source = cast(dict[str, Any], ref["source"])
        cid = str(source["conversation_id"])
        target = owned_meta(r, uid, cid)
        encrypted = bool(target.get("encrypted"))
        if encrypted and (not current_meta.get("encrypted") or key is None):
            raise RefError("encrypted_ref_requires_encrypted_conversation", "加密对话只能引用到加密对话，请新建或切换到加密对话", 400)
        try:
            target_k = supplied.get(cid) or (target_key(r, uid, current, cid, key) if encrypted else None)
        except Exception as exc:
            raise RefError("credential_invalid", "当前对话的授权凭证无法解密，请重新打开对话", 403) from exc
        if cid in supplied and not encrypted:
            raise RefError("invalid_credentials", "明文目标不需要解密凭证")
        read_ref(r, uid, ref, target_k, include_messages=False)
        source["encrypted"] = encrypted
        label = "对话" if ref["kind"] == "conversation_full" else (
            "用户消息" if source["message_role"] == "user" else "Agent 工作")
        ref["title"] = ("加密对话" if label == "对话" else f"加密对话中的{label}") if encrypted else (
            str(target.get("title") or "对话") + (f" · {label}" if label != "对话" else ""))
        normalized.append(ref)
        if encrypted and cid != current and target_k is not None:
            grants[cid] = target_k
            if ref["kind"] == "conversation_full":
                granularity[cid] = "full"
            else:
                granularity.setdefault(cid, "message")
        elif not encrypted and cid != current and ref["kind"] == "conversation_full":
            plaintext_full_draft_targets.append(cid)
    try:
        patch = (
            persist_grants(r, uid, current, key, grants, granularity=granularity)
            if grants and key is not None
            else {}
        )
        if plaintext_full_draft_targets:
            draft_patch = grant_draft_visibility(r, uid, current, plaintext_full_draft_targets)
            if draft_patch:
                patch = {**patch, **draft_patch}
    except Exception as exc:
        raise RefError("credential_persistence_failed", "引用凭证保存失败，本次消息未发送，请重试", 503) from exc
    return normalized, patch


def resolve_ref(
    r: Any, uid: str, current: str, key: bytes | None, raw_ref: dict[str, Any], *,
    conversation_projection: ConversationProjection | None = None,
) -> dict[str, Any]:
    """读取失效态不弹授权、不起 run，也不追随新 run。"""
    try:
        ref = normalize_ref(raw_ref)
        current_meta = owned_meta(r, uid, current)
        target = str(ref["source"]["conversation_id"])
        meta = owned_meta(r, uid, target)
        if meta.get("encrypted") and not current_meta.get("encrypted"):
            raise RefError("encrypted_ref_requires_encrypted_conversation", "请切换到加密对话后引用", 403)
        try:
            target_k = target_key(r, uid, current, target, key) if meta.get("encrypted") else None
        except Exception as exc:
            raise RefError("credential_invalid", "引用凭证已失效，请重新引用", 403) from exc
        return read_ref(r, uid, ref, target_k, conversation_projection=conversation_projection)
    except RefError as exc:
        return {"success": False, "status": exc.code, "error": exc.message}

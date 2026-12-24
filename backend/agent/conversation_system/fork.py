"""对话 fork（续聊）：把一个已存在的对话整段克隆为一个新对话。

设计目标：新对话从一开始就带着源对话的完整上下文，agent 视角下就是"我们之前聊
到 X，现在继续"。用户视角下"当前对话就是当前对话"，源对话只是出处。

加密策略（per-conv K，wrapped K 仅作兜底，详见 docs/devdoc/ENCRYPTION.md）：
- 每个对话有独立的 K_conv。fork 时 client 现场生成 K_child，让消息密文从 K_parent
  重加密到 K_child。client 把 K_parent 和 K_child 用 transport.pub 包好上送，
  server 用 transport.priv 解出来跑 fork，用完即清 —— 跟 chat_v2 用 K_conv 的
  lifecycle 同档（contextvar + finally clear，无 secure-zero，木桶效应对齐）。
- child 顶层 meta 存 wrapped_parent_kconv = AES-GCM(K_parent, K_child)，client 算
  好上送，server 只存 opaque blob。严格意义上 client 用 K_user 总能解所有 K_conv，
  所以该字段冗余；但保留它做"父对话被删后 child 仍自包含访问父原文（如未来 lineage
  awareness 功能 / 历史回看）"的兜底。

trim 黑名单（仅处理已验证摘要之外的尾部；摘要覆盖前缀完整保留）：
  1. 未配对的 assistant tool_call（没收到对应 tool_result）
  2. 孤儿 tool_result（没有上游 tool_call）
  3. content 和 tool_calls 都空的 assistant 消息（流式中断残留）
  4. role=user 但 content 完全空的消息（极少见，安全保险）
错误标记（metadata.error / aborted）的消息**保留** —— 错误本身也是对话信息。

继承的元数据字段：agent_id / encrypted / flowtask_project_id / flowtask_folder_id /
  active_skill_prompt / active_skill_user_injection。经验证的普通摘要另建子对话记录。
  不继承：active_chat_v2_run_id（runtime）/ usage_stats（fork
  后归零重新统计）/ bound_device_id / active_device_id / title_user_set（让 Title
  agent 在 forked 标记下有自己的节奏）。

UX 元数据：forked_from = {conv_id, msg_id, msg_index, source_title_snapshot,
  source_agent_id, user_msg_count_at_fork}。其中 user_msg_count_at_fork 用于
  title-agent guard（fork 后 user 新增 < 3 条时跳过自动起名）。lineage_root
  指向整棵 fork 树的根，v1 写入不读，给 v2 lineage awareness 用。
"""
from __future__ import annotations

import json
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple, cast

from agent.conversation_system.message_crypto import (
    decrypt_message_for_use,
    encrypt_message_for_storage,
    has_encrypted_flops_refs,
    require_decrypted_flops_refs,
)
from .store import (
    _decode_redis,  # pyright: ignore[reportPrivateUsage]
    _generate_msg_id,  # pyright: ignore[reportPrivateUsage]
    _hs_double_write_conv,  # pyright: ignore[reportPrivateUsage]
    _meta_for_persistence,  # pyright: ignore[reportPrivateUsage]
    add_conversation_to_flowtask_folder,
    add_conversation_to_flowtask_project,
    compaction_data_key,
    compaction_order_key,
    conversation_meta_key,
    message_order_key,
)
from agent.conversation_system.data import message as _message_data
from agent.conversation_system.data import hybrid_store as _hybrid_store
from flops_agent.seams.compaction_store import CompactionRecord
from infra.sqlite import transaction
from .agent_run_crypto import is_protected_run_text
from .conversation_grants import (
    authoritative_meta,
    fork_draft_visibility_state,
    fork_reference_grants,
)


__all__ = [
    "fork_conversation",
    "descendants_key",
    "FORKED_META_DROP_FIELDS",
]


def descendants_key(user_id: str, conversation_id: str) -> str:
    """source conv 的 fork 子嗣索引（SET<child_conv_id>）。
    v1 写入不读；给未来 lineage awareness（兄弟分支感知）用。
    """
    return f"conversation:{user_id}:{conversation_id}:descendants"


# fork 时**不**带入新 conv 的字段（runtime state / 与新身份不符的标记）。
# K_conv 相关字段（k_conv_blob）会在 fork 流程里被 caller 提供的 child 版本覆盖。
FORKED_META_DROP_FIELDS = frozenset(
    {
        "id",
        "authorized_conversations",
        "authorized_conversations_ciphertext",
        "authorized_conversation_scopes",
        "authorized_conversation_granularity",
        "draft_visibility_grants",
        "draft_visibility_revoked",
        "subagent_children",
        "subagent_children_ciphertext",
        "authorized_agents",
        "authorized_agents_ciphertext",
        "created_at",
        "updated_at",
        "active_chat_v2_run_id",
        "usage_stats",
        # Request budgets authenticate the parent's wire, model and history.
        # The endpoint computes a fresh child estimate while its key is available.
        "context_usage_snapshot",
        "context_projection_snapshot",
        "context_usage",
        "context_projection_l1",
        "title_user_set",
        # 与 conv 身份强绑定的 wire/key 字段：child 版本由 caller 通过新参数提供
        "k_conv_blob",
        "title",
        "title_ciphertext",
        # 父对话累积的 fork 元数据：child 这一份是自己的（child 的 forked_from 单独写）
        "forked_from",
        "lineage_root",
        "wrapped_parent_kconv",
        # Projection state authenticates the parent's message-id namespace.
        # The child adopts retained summaries into its own fresh generation.
        "context_projection_state_v1",
        "active_context_summary_id",
        # 父对话 message_count（child 重算）
        "message_count",
        # per-conv K 加密字段：跟 title 同款问题——child 是全新 K_child，父密文原样带过来
        # 永远解不开。preview 会在 child 收到第一条消息时同步用 K_child 重写，自愈快；
        # summary_* 要等后台概括下一次成功才会被覆盖，中间会一直显示服务端哨兵占位符。
        # 干脆都不带：child 在此之前本就该是"新对话、还没有概括/预览"的状态。
        "preview",
        "preview_ciphertext",
        "summary_overall",
        "summary_overall_ciphertext",
        "summary_latest",
        "summary_latest_ciphertext",
    }
)


# --- 消息 trim（trim 黑名单见模块 docstring） ---------------------------------


def _is_meaningful_user_msg(msg: Dict[str, Any]) -> bool:
    """role=user 但 content 完全空 = trim。"""
    if msg.get("role") != "user":
        return True  # 非 user，本规则不裁
    content = msg.get("content")
    if content is None:
        return False
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        # 多模态 content 数组：至少有一个非空 part 才算有意义
        for part in cast(List[Any], content):
            if isinstance(part, dict):
                part = cast(Dict[str, Any], part)
                t = part.get("text")
                if isinstance(t, str) and t.strip():
                    return True
                if part.get("type") in ("image_url", "image", "input_image"):
                    return True
                if part.get("type") == "tool_use":
                    return True
            elif isinstance(part, str) and part.strip():
                return True
        return False
    # 其它形态（罕见）保守保留
    return True


def _is_meaningful_assistant_msg(msg: Dict[str, Any]) -> bool:
    """assistant 消息：content 空 + tool_calls 空 → trim（流式中断残留）。"""
    if msg.get("role") != "assistant":
        return True
    content = msg.get("content")
    tool_calls = msg.get("tool_calls")
    has_content = False
    if isinstance(content, str):
        has_content = bool(content.strip())
    elif isinstance(content, list):
        has_content = any(
            (isinstance(p, dict) and (cast(Dict[str, Any], p).get("text") or "").strip())
            or (isinstance(p, str) and p.strip())
            for p in cast(List[Any], content)
        )
    elif content not in (None, ""):
        has_content = True
    has_tool_calls = isinstance(tool_calls, list) and len(cast(List[Any], tool_calls)) > 0
    return has_content or has_tool_calls


def _is_error_aborted(msg: Dict[str, Any]) -> bool:
    """metadata 里带 error / aborted 标记 → trim。"""
    meta = msg.get("metadata")
    if not isinstance(meta, dict):
        return False
    meta = cast(Dict[str, Any], meta)
    for k in ("error", "aborted", "is_error", "is_aborted"):
        v = meta.get(k)
        if v is True or (isinstance(v, str) and v.strip()):
            return True
    return False


def _trim_messages_for_fork(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按 trim 黑名单丢弃不该带入新 conv 的消息，保留语义连续性。

    顺序：
      1. 先丢 empty user / empty assistant / error-aborted
      2. 再扫一遍 tool_call ↔ tool_result 配对，丢孤儿
         （第 1 步如果先丢了某条 assistant，它原本绑定的 tool_result 在第 2 步会变孤儿被丢）
    """
    # Phase 1: pointwise filters
    phase1: List[Dict[str, Any]] = []
    for m in messages:
        if _is_error_aborted(m):
            continue
        if not _is_meaningful_user_msg(m):
            continue
        if not _is_meaningful_assistant_msg(m):
            continue
        phase1.append(m)

    # Phase 2: tool_call ↔ tool_result pairing
    # 收集 phase1 里 assistant.tool_calls[*].id 的全集（pending），按 tool_call_id 配对
    pending_call_ids: set[str] = set()
    for m in phase1:
        if m.get("role") == "assistant":
            tcs = m.get("tool_calls")
            if isinstance(tcs, list):
                for tc in cast(List[Any], tcs):
                    if isinstance(tc, dict):
                        tc = cast(Dict[str, Any], tc)
                        tcid = tc.get("id")
                        if isinstance(tcid, str) and tcid:
                            pending_call_ids.add(tcid)
        elif m.get("role") == "tool":
            # 暂时不动 — pending_call_ids 收齐后再判定
            pass

    # 收集 phase1 里 tool 消息的 tool_call_id 全集
    seen_result_ids: set[str] = set()
    for m in phase1:
        if m.get("role") == "tool":
            tcid = m.get("tool_call_id")
            if isinstance(tcid, str) and tcid:
                seen_result_ids.add(tcid)

    # 孤儿 tool_call：assistant.tool_calls 里的 id 没有对应的 tool 消息回应
    # 孤儿 tool_result：tool.tool_call_id 没有上游 assistant.tool_calls[*].id
    orphan_call_ids = pending_call_ids - seen_result_ids
    orphan_result_ids = seen_result_ids - pending_call_ids

    out: List[Dict[str, Any]] = []
    for m in phase1:
        if m.get("role") == "assistant":
            tcs = m.get("tool_calls")
            if isinstance(tcs, list) and tcs:
                tcs = cast(List[Any], tcs)
                # 如果该 assistant 的 tool_calls 全部都是孤儿 → 看 content 是否有意义
                tc_ids: List[str] = []
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    tc = cast(Dict[str, Any], tc)
                    tcid_val = tc.get("id")
                    if isinstance(tcid_val, str):
                        tc_ids.append(tcid_val)
                if tc_ids and all(tid in orphan_call_ids for tid in tc_ids):
                    # 整条都是未完成 tool_call。content 有意义则把 tool_calls 去掉留 text；
                    # content 也没东西则整条丢
                    new_m = dict(m)
                    new_m.pop("tool_calls", None)
                    if _is_meaningful_assistant_msg(new_m):
                        out.append(new_m)
                    continue
                # 部分孤儿 tool_call：把孤儿条目从 tool_calls 里剔除
                if any(tid in orphan_call_ids for tid in tc_ids):
                    new_m = dict(m)
                    new_tcs: List[Any] = []
                    for tc in tcs:
                        if not isinstance(tc, dict):
                            continue
                        tc = cast(Dict[str, Any], tc)
                        if tc.get("id") not in orphan_call_ids:
                            new_tcs.append(tc)
                    new_m["tool_calls"] = new_tcs
                    out.append(new_m)
                    continue
        elif m.get("role") == "tool":
            tcid = m.get("tool_call_id")
            if isinstance(tcid, str) and tcid in orphan_result_ids:
                continue
        out.append(m)

    return out


# --- 主流程 ----------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_cid() -> str:
    return secrets.token_hex(16)


def _read_source_messages_and_compactions(
    r: Any, user_id: str, src_cid: str
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    # SQLite is the canonical history and compaction store.  In particular,
    # context generations are committed there atomically and are deliberately
    # not mirrored back to the legacy Redis compaction keys.  Reading Redis
    # first made every modern fork look as though it had no summaries.
    row = _hybrid_store.get_conversation(src_cid)
    if row is not None and row.get("user_id") == user_id:
        return (
            [dict(message) for message in _hybrid_store.get_conv_messages(src_cid)],
            [dict(record) for record in _hybrid_store.list_conv_compactions(src_cid)],
        )

    # Redis remains a read-only compatibility fallback for pre-migration
    # conversations.  Never mix its stale records with a SQLite source.
    order_k = message_order_key(user_id, src_cid)
    msg_ids: List[Any] = r.lrange(order_k, 0, -1) or []
    messages: List[Dict[str, Any]] = []
    for raw_mid in msg_ids:
        mid = _decode_redis(raw_mid) or ""
        if not mid:
            continue
        # message:* body 已退役，源消息体从 SQLite(SoT) 读 raw stored 形态（含密文，
        # _row_to_dict 不解密，正好供 fork 原样复制）；顺序仍走 Redis message_order。
        one = _message_data.get_message(src_cid, mid)
        if isinstance(one, dict):
            messages.append(one)

    comp_k = compaction_order_key(user_id, src_cid)
    cids: List[Any] = r.lrange(comp_k, 0, -1) or []
    compactions: List[Dict[str, Any]] = []
    for raw_cid in cids:
        cid = _decode_redis(raw_cid) or ""
        if not cid:
            continue
        cb = _decode_redis(r.get(compaction_data_key(user_id, src_cid, cid)))
        if not cb:
            continue
        try:
            rec = json.loads(cb)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            compactions.append(cast(Dict[str, Any], rec))
    return messages, compactions


def _authoritative_source_meta(
    user_id: str, src_cid: str, fallback: Dict[str, Any]
) -> Dict[str, Any]:
    """Return the source's authoritative metadata when it has migrated.

    The Redis root key is still needed for old conversations, but it cannot
    supply a durable projection state or active-summary pointer after the
    SQLite migration.  Ownership is checked before flattening the row.
    """
    row = _hybrid_store.get_conversation(src_cid)
    if row is None or row.get("user_id") != user_id:
        return fallback
    meta = dict(cast(Dict[str, Any], row.get("meta") or {}))
    for key, value in row.items():
        if key != "meta":
            meta[key] = value
    return meta


def _preserved_compactions(
    source_messages: List[Dict[str, Any]],
    forked_messages: List[Dict[str, Any]],
    source_compactions: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Keep only summaries whose complete covered prefix survived verbatim.

    A fork may trim an interrupted tool exchange in front of, inside, or
    behind a summary boundary.  Copying that summary across such a boundary
    would let the child project information that no longer belongs to its
    history.  The consecutive unchanged prefix is the only safe coverage.
    """
    unchanged_prefix = 0
    for source, child in zip(source_messages, forked_messages):
        if source != child:
            break
        unchanged_prefix += 1
    kept: List[Dict[str, Any]] = []
    for record in source_compactions:
        end = record.get("covers_exclusive_end")
        if isinstance(end, int) and not isinstance(end, bool) and 0 <= end <= unchanged_prefix:
            kept.append(dict(record))
    return kept


def _verified_fork_compaction(
    source_meta: Dict[str, Any], source_messages: List[Dict[str, Any]],
    candidates: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Select the newest authenticated checkpoint within the source snapshot.

    Validate each boundary independently: a later source edit or missing archive
    must not hide an earlier exact checkpoint. Archives alone are not evidence.
    The captured source generation limits selection even if a concurrent writer
    publishes newer archives after the message snapshot was read.
    """
    from flops_agent.engine import stable_compaction as stable

    state = source_meta.get(stable.STATE_KEY)
    if not isinstance(state, dict):
        return []
    state = cast(Dict[str, Any], state)
    if state.get("history_digest_version") not in stable.VERIFIED_DIGEST_VERSIONS:
        return []
    active_id = state.get("active_summary_id")
    limit = state.get("tail_start")
    if (not isinstance(active_id, str) or not active_id
            or source_meta.get("active_context_summary_id") != active_id
            or not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0):
        return []
    try:
        field = stable.identity_field_of(state)
    except stable.ProjectionFailure:
        return []
    if field is not None and field != "_msg_id":
        return []

    raw_checkpoints = state.get("summary_checkpoints")
    checkpoints: List[Dict[str, Any]] = [
        dict(cast(Dict[str, Any], cp)) for cp in cast(List[Any], raw_checkpoints)
        if isinstance(cp, dict)
    ] if isinstance(raw_checkpoints, list) else []
    checkpoints.append({"summary_id": active_id, "covers_exclusive_end": limit,
                        "prefix_sha256": state.get("prefix_history_sha256")})
    checkpoints = [cp for cp in checkpoints
                   if isinstance(cp.get("covers_exclusive_end"), int)
                   and not isinstance(cp["covers_exclusive_end"], bool)
                   and 0 < cp["covers_exclusive_end"] <= min(limit, len(source_messages))]
    # A missing identity cannot authenticate any prefix containing that message.
    identified_end = next((i for i, message in enumerate(source_messages)
                           if field and stable.message_identity(message, field) is None),
                          len(source_messages))
    checkpoints = [cp for cp in checkpoints if cp["covers_exclusive_end"] <= identified_end]
    digests = stable.chain_digests_at(
        source_messages, [cp["covers_exclusive_end"] for cp in checkpoints], identity_field=field,
    )
    for cp in sorted(checkpoints, key=lambda cp: cp["covers_exclusive_end"], reverse=True):
        end = cp["covers_exclusive_end"]
        if digests.get(end) != cp.get("prefix_sha256"):
            continue
        for record in candidates:
            if (record.get("id") == cp.get("summary_id")
                    and isinstance(record.get("id"), str) and record["id"]
                    and record.get("covers_exclusive_end") == end
                    and isinstance(record.get("summary_text"), str)
                    and record["summary_text"].strip()
                    and not is_protected_run_text(record["summary_text"])):
                return [dict(record)]
    return []


def _encrypt_plaintext_messages(
    plain_messages: List[Dict[str, Any]],
    k_child: bytes,
    encrypted: bool,
    *, encrypt_refs: bool | None = None,
) -> List[Dict[str, Any]]:
    """已经解密为明文形态的消息列表 → 用 K_child 重加密落地形态。
    encrypted=False 时原样 deep-copy 返回。"""
    if not encrypted:
        return [dict(m) for m in plain_messages]
    out: List[Dict[str, Any]] = []
    for m in plain_messages:
        out.append(encrypt_message_for_storage(dict(m), k_child, encrypt_refs=encrypt_refs))
    return out


def _allocate_new_msg_ids(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """给新 conv 命名空间下的消息分配新 _msg_id，重写 _parent_msg_id 链。
    保留 _msg_index 由 _write_*_for_fork 重新分配。"""
    out: List[Dict[str, Any]] = []
    prev_new_id: Optional[str] = None
    for m in messages:
        new_m = dict(m)
        new_m.pop("_msg_id", None)
        new_m.pop("_msg_index", None)
        new_m.pop("_parent_msg_id", None)
        nid = _generate_msg_id()
        new_m["_msg_id"] = nid
        new_m["_parent_msg_id"] = prev_new_id
        out.append(new_m)
        prev_new_id = nid
    return out


def _child_summary_generation(
    child_messages: List[Dict[str, Any]],
    child_meta: Dict[str, Any],
    active_data: Dict[str, Any],
    source_meta: Dict[str, Any],
) -> tuple[CompactionRecord, Dict[str, Any]]:
    """Create a child-owned verified generation for a retained summary.

    ``ensure`` intentionally refuses to adopt pre-generation archives, so a
    copied summary needs its own CAS generation here.  Its identity chain is
    calculated from freshly allocated child message ids. Explicit user trust
    remains labelled with its original provenance; it is not source verification.
    """
    from flops_agent.engine import stable_compaction as stable
    from . import compress, context_policy

    active = CompactionRecord(
        id=f"cs-{uuid.uuid4().hex}", summary_text=str(active_data["summary_text"]),
        covers_exclusive_end=int(active_data["covers_exclusive_end"]),
    )
    model_id = child_meta.get("model") if isinstance(child_meta.get("model"), str) else None
    state = stable.initial_state(
        *compress.context_policy_config(), child_messages, active,
        format_metadata=context_policy.format_message_metadata,
        window_usable=compress.model_max_input_tokens_for(model_id),
        identity_field="_msg_id",
    )
    source_state = source_meta.get(stable.STATE_KEY)
    if isinstance(source_state, dict):
        trust = cast(Dict[str, Any], source_state).get("legacy_summary_trust")
        if trust is not None:
            from copy import deepcopy
            state["legacy_summary_trust"] = deepcopy(trust)
            state["reason"] = "user_trusted_legacy_summary"
    return active, state


def _write_new_conv_pipeline(
    r: Any,
    user_id: str,
    new_cid: str,
    meta: Dict[str, Any],
    messages: List[Dict[str, Any]],
    src_cid: str,
) -> None:
    """Publish the Redis discovery indexes after SQLite commits the fork."""
    pipe = r.pipeline(transaction=True)

    # 1. meta
    persist_meta = _meta_for_persistence(meta)
    pipe.set(
        conversation_meta_key(user_id, new_cid),
        json.dumps(persist_meta, ensure_ascii=False),
    )

    # 2. messages (chunked variadic RPUSH instead of K separate commands)
    order_k = message_order_key(user_id, new_cid)
    pipe.delete(order_k)
    mids = [m["_msg_id"] for m in messages]
    for i in range(0, len(mids), 1000):
        pipe.rpush(order_k, *mids[i : i + 1000])

    # 3. user 会话集合
    pipe.sadd(f"conversations:{user_id}", new_cid)

    # 4. 源 conv 的 fork 子嗣索引（v2 lineage awareness 用，v1 写不读）
    pipe.sadd(descendants_key(user_id, src_cid), new_cid)

    pipe.execute()


def fork_conversation(
    r: Any,
    user_id: str,
    src_cid: str,
    *,
    k_parent: Optional[bytes],
    k_child: Optional[bytes],
    k_child_blob_b64: Optional[str],
    new_title_ciphertext: Optional[str],
    new_title_plain: Optional[str],
    wrapped_parent_kconv_b64: Optional[str],
    source_title_ciphertext: Optional[str] = None,
) -> Dict[str, Any]:
    """把 src_cid 整段 fork 出一个新 conv，返回新 conv 的 cid + meta。

    加密对话（src.encrypted=True）：
      - k_parent / k_child 必须提供（32B 各自）
      - k_child_blob_b64 = AES-GCM(K_child, K_user)，client 算好（与 /new 同款）
      - new_title_ciphertext = AES-GCM(plain_title + "（续）", K_child)
      - wrapped_parent_kconv_b64 = AES-GCM(K_parent_bytes, K_child)，client 算好
    明文对话（src.encrypted=False）：
      - 上述加密参数全部不需要；title 用 new_title_plain 直接落明文

    抛 ValueError 表示输入不合法（caller 转 400）；其它异常 caller 转 500。
    """
    src_key = conversation_meta_key(user_id, src_cid)
    from .data import deletions as _deletion_data
    if _deletion_data.is_conversation_deleting(src_cid, user_id=user_id):
        raise ValueError("source conversation is being deleted")
    if not r.exists(src_key):
        raise ValueError("source conversation not found")

    raw = _decode_redis(r.get(src_key))
    if not raw:
        raise ValueError("source conversation not readable")
    try:
        src_meta = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"source meta corrupted: {e}")
    if not isinstance(src_meta, dict):
        raise ValueError("source meta not a dict")
    src_meta = cast(Dict[str, Any], src_meta)
    src_meta = _authoritative_source_meta(user_id, src_cid, src_meta)

    src_encrypted = bool(src_meta.get("encrypted"))

    # 加密路径参数校验
    if src_encrypted:
        if not isinstance(k_parent, (bytes, bytearray)) or len(k_parent) != 32:
            raise ValueError("k_parent must be 32 bytes for encrypted source")
        if not isinstance(k_child, (bytes, bytearray)) or len(k_child) != 32:
            raise ValueError("k_child must be 32 bytes for encrypted source")
        if not isinstance(k_child_blob_b64, str) or not k_child_blob_b64.strip():
            raise ValueError("k_child_blob is required for encrypted source")
        if not isinstance(new_title_ciphertext, str) or not new_title_ciphertext.strip():
            raise ValueError("new_title_ciphertext is required for encrypted source")
        if not isinstance(wrapped_parent_kconv_b64, str) or not wrapped_parent_kconv_b64.strip():
            raise ValueError("wrapped_parent_kconv is required for encrypted source")
    else:
        if not isinstance(new_title_plain, str) or not new_title_plain.strip():
            raise ValueError("new_title is required for plaintext source")

    # 读取源全部消息 + compactions
    src_messages, src_compactions = _read_source_messages_and_compactions(r, user_id, src_cid)

    # Step 1: 解密到明文（加密 conv 才需要；明文 conv 就是 dict copy）
    if src_encrypted:
        plaintext_messages: List[Dict[str, Any]] = [
            decrypt_message_for_use(m, k_parent or b"")
            for m in src_messages
        ]
    else:
        plaintext_messages = [dict(m) for m in src_messages]

    # Ref 解密失败保留父密文供恢复；不能把它当成已完成解密的消息换钥保存到 child。
    # 在 trim/分配 id/写入之前检查，避免失败 Ref 被裁剪规则掩盖。
    for message in plaintext_messages:
        require_decrypted_flops_refs(message)

    # Authenticate against the captured canonical source BEFORE protocol cleanup.
    # Covered history is represented by the summary, not raw tool messages on
    # the model wire. Rewriting it to pair old interrupted calls needlessly
    # destroys valid checkpoints. Only the uncovered tail needs fork cleanup.
    # A tail result cannot pair with a call hidden inside the summary.
    selected_compactions = _verified_fork_compaction(
        src_meta, plaintext_messages, src_compactions
    )
    covered_end = int(selected_compactions[0]["covers_exclusive_end"]) if selected_compactions else 0
    trimmed_plain = (plaintext_messages[:covered_end]
                     + _trim_messages_for_fork(plaintext_messages[covered_end:]))
    # Keep the inheritance invariant explicit even if cleanup changes later.
    selected_compactions = _preserved_compactions(
        plaintext_messages, trimmed_plain, selected_compactions
    )
    src_auth_meta = authoritative_meta(r, user_id, src_cid)
    ref_grants = fork_reference_grants(
        src_auth_meta, trimmed_plain, src_cid,
        k_parent or b"", k_child or b"",
    ) if src_encrypted else {}
    draft_vis_state = fork_draft_visibility_state(
        src_auth_meta,
        trimmed_plain,
        retained_full_targets=cast(List[str], ref_grants.get("draft_visibility_grants") or []),
    )

    if src_encrypted:
        from copy import deepcopy
        from agent.llm_system.responses_metadata import rekey_history
        # Only deep-copy metadata on messages that actually carry Responses state
        # instead of deep-copying the entire multi-MB message list.
        rekeyed_plain: List[Dict[str, Any]] = []
        for message in trimmed_plain:
            meta_raw = message.get("metadata")
            if isinstance(meta_raw, dict) and (
                "responses_history" in meta_raw or "responses_display_ciphertext" in meta_raw
            ):
                cloned: Dict[str, Any] = {
                    **message,
                    "metadata": deepcopy(cast(Dict[str, Any], meta_raw)),
                }
                rekey_history(cloned, user_id=user_id, old_key=k_parent or b"", new_key=k_child or b"")
                rekeyed_plain.append(cloned)
            else:
                rekeyed_plain.append(message)
        trimmed_plain = rekeyed_plain

    # Step 3: 用 K_child 重新加密（如果 encrypted），并分配新 _msg_id 链
    child_plain_messages = _allocate_new_msg_ids(trimmed_plain)
    transcrypted_messages = _encrypt_plaintext_messages(
        child_plain_messages, k_child or b"", src_encrypted,
        encrypt_refs=True if any(has_encrypted_flops_refs(m) for m in src_messages) else None,
    )
    final_messages = transcrypted_messages

    # 构造 child meta
    child_cid = _new_cid()
    now = _now_iso()

    child_meta: Dict[str, Any] = {}
    for k, v in src_meta.items():
        if k in FORKED_META_DROP_FIELDS:
            continue
        child_meta[k] = v
    child_meta["id"] = child_cid
    child_meta["user_id"] = user_id
    child_meta["created_at"] = now
    child_meta["updated_at"] = now
    child_meta["message_count"] = len(final_messages)
    child_meta.update(ref_grants)
    child_meta.pop("draft_visibility_grants", None)
    child_meta.pop("draft_visibility_revoked", None)
    child_meta.update(draft_vis_state)

    # title
    if src_encrypted:
        child_meta["encrypted"] = True
        child_meta["k_conv_blob"] = k_child_blob_b64
        child_meta["title_ciphertext"] = new_title_ciphertext
        child_meta["wrapped_parent_kconv"] = wrapped_parent_kconv_b64
        # title 字段同时给个占位 —— server 端列表 endpoint / 老 client 都按 bracket
        # 访问 conv["title"]，缺字段会 KeyError → 500。客户端拿到后用 title_ciphertext
        # 解出真正 title 覆盖；解不出来就显示这个占位。跟新建加密 conv 的占位 "新对话"
        # 是同款策略。
        child_meta["title"] = "新对话"
    else:
        child_meta["title"] = (new_title_plain or "").strip() or "新对话"

    # forked_from + lineage_root
    # 源 title 快照（child UI 显示"来自 X" tag 用，源后改名不跟随）：
    #   - 加密 conv：客户端把 src plain title 用 K_child 重加密发上来（与正文消息同款），
    #     存为 source_title_ciphertext；client 渲染时用 K_child 解。server 看不到明文。
    #     若 client 没传，则 UI 退化为"由其它对话续聊而来"占位（不影响功能）。
    #   - 明文 conv：source title 本身就是明文字段，直接快照
    source_title_snapshot_plain: Optional[str] = None
    source_title_snapshot_ct: Optional[str] = None
    if src_encrypted:
        if isinstance(source_title_ciphertext, str) and source_title_ciphertext.strip():
            source_title_snapshot_ct = source_title_ciphertext.strip()
    else:
        source_title_snapshot_plain = (src_meta.get("title") or "").strip() or None

    user_msg_count_at_fork = sum(
        1 for m in final_messages if m.get("role") == "user"
    )
    last_msg_id = final_messages[-1].get("_msg_id") if final_messages else None
    last_msg_index = len(final_messages) - 1 if final_messages else -1

    child_meta["forked_from"] = {
        "conv_id": src_cid,
        "msg_id": last_msg_id,
        "msg_index": last_msg_index,
        "source_title_snapshot": source_title_snapshot_plain,
        "source_title_ciphertext": source_title_snapshot_ct,
        "source_agent_id": src_meta.get("bound_agent_id") or src_meta.get("agent_id") or None,
        "user_msg_count_at_fork": user_msg_count_at_fork,
        "forked_at": now,
    }
    # lineage_root：源 conv 是否也是 fork 出来的？是 → 沿用其 lineage_root；
    # 否则 → 源 conv 自己就是根
    src_lineage_root = None
    src_fork_meta = src_meta.get("forked_from")
    if isinstance(src_fork_meta, dict):
        src_lineage_root = src_meta.get("lineage_root")
    child_meta["lineage_root"] = (src_lineage_root or src_cid)

    generation = _child_summary_generation(
        child_plain_messages, child_meta, selected_compactions[0], src_meta
    ) if selected_compactions else None

    # Commit the canonical child and its first generation before publishing it.
    # Pre-serialize all K SQLite rows OUTSIDE the global SQLite write lock so the
    # transaction holds only one bulk executemany + one head sync + one O(1) CAS.
    from .data import context_policy as persistence
    from .data import message as message_data
    from .store import prepare_bulk_msg_rows

    bulk_rows = prepare_bulk_msg_rows(user_id, child_cid, final_messages)
    child_summary_id = None
    child_summary_dicts: List[Dict[str, Any]] = []
    with transaction() as tx:
        _hs_double_write_conv(user_id, child_cid, _meta_for_persistence(child_meta))
        message_data.bulk_insert_new_conversation_messages(child_cid, bulk_rows, connection=tx)
        if generation is not None:
            record, state = generation
            cov_end = int(record.covers_exclusive_end)
            last_cov_id = str(child_plain_messages[cov_end - 1]["_msg_id"]) if cov_end > 0 else ""
            if not persistence.compare_and_swap(
                user_id, child_cid, None, state, record=record,
                expected_prefix_guard=(0, cov_end, last_cov_id, cov_end - 1),
            ):
                raise RuntimeError("fork child context generation was concurrently initialized")
            child_summary_id = record.id
            child_summary_dicts = [{
                "id": record.id,
                "summary_text": record.summary_text,
                "covers_exclusive_end": cov_end,
                "supersedes": record.supersedes,
                "created_at": record.created_at,
            }]
    _write_new_conv_pipeline(r, user_id, child_cid, child_meta, final_messages, src_cid)
    if child_summary_id is not None:
        child_meta["active_context_summary_id"] = child_summary_id

    # FlowTask 反向索引同步（继承自源 conv）
    ftpid = (child_meta.get("flowtask_project_id") or "").strip() if isinstance(child_meta.get("flowtask_project_id"), str) else ""
    if ftpid:
        try:
            add_conversation_to_flowtask_project(r, user_id, ftpid, child_cid)
        except Exception:
            pass
    ftfid = (child_meta.get("flowtask_folder_id") or "").strip() if isinstance(child_meta.get("flowtask_folder_id"), str) else ""
    if ftfid:
        try:
            add_conversation_to_flowtask_folder(r, user_id, ftfid, child_cid)
        except Exception:
            pass

    return {
        "id": child_cid,
        "meta": child_meta,
        "message_count": len(final_messages),
        "messages": final_messages,
        "plain_messages": child_plain_messages,
        "context_summaries": child_summary_dicts,
    }

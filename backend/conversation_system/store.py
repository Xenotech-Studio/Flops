"""
对话在 Redis 中的存储：根 key 仅存会话元数据；每条消息独立 key；压缩归档独立 key；顺序由 LIST 维护。

键：
- conversation:{user_id}:{conversation_id}
  元数据 JSON（不含 messages / context_summaries 数组；含 message_count 等）
- conversation:{user_id}:{conversation_id}:message_order
  LIST，元素为 message id（字符串），顺序即对话顺序
- message:{user_id}:{conversation_id}:{msg_id}
  单条消息的 JSON（可含内部字段 _msg_id / _msg_index，合并返回 API 时会剥离）
- conversation:{user_id}:{conversation_id}:compaction_order
  LIST，compaction 记录 id
- compaction:{user_id}:{conversation_id}:{compaction_id}
  单条压缩归档（context_summaries 元素）

对外仍使用合并后的 dict：messages、context_summaries 与 HTTP API 形状一致。
"""
from __future__ import annotations

import json
import secrets
from typing import Any, Dict, List, Optional, Tuple

from .crypto_context import get_active_kconv
from .message_crypto import decrypt_message_for_use, encrypt_message_for_storage

# _msg_id：每条消息的唯一 redis key 标识，写一次定终生（一旦 _write_messages 给它分配，
#   后续重写不再改；保证不同分支不会共享同一 redis key）。**不能在 load 出口剥掉**——
#   否则 round-trip save 时会被当成新消息分配新 id，原 redis key 立刻 orphan。
# _parent_msg_id：在自己所属分支里的前驱 msg_id；首条为 None。同理 round-trip 需要保留。
# _msg_index：当前 active branch 里的位置；rewrite-on-save，跨分支复用同一数字（无害），
#   可以在 API 出口剥掉。
INTERNAL_MSG_KEYS = frozenset({"_msg_index"})


def _generate_msg_id() -> str:
    """生成一个 conv 内唯一的 msg_id。

    格式 m_<16 hex>，64 bits 随机熵；在单 conv 的生命周期里碰撞概率 ~ 2^-32（即便累计
    10 万条消息），实际可忽略。需要严格无碰撞可以改 uuid4 或 ulid。
    """
    return f"m_{secrets.token_hex(8)}"


def _decode_redis(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def parse_conversation_key(conv_key: str) -> Optional[Tuple[str, str]]:
    """conversation:{user_id}:{conversation_id} -> (user_id, conversation_id)。"""
    if not conv_key.startswith("conversation:"):
        return None
    rest = conv_key[len("conversation:") :]
    idx = rest.find(":")
    if idx <= 0 or idx >= len(rest) - 1:
        return None
    return rest[:idx], rest[idx + 1 :]


def conversation_meta_key(user_id: str, conversation_id: str) -> str:
    return f"conversation:{user_id}:{conversation_id}"


def message_order_key(user_id: str, conversation_id: str) -> str:
    return f"conversation:{user_id}:{conversation_id}:message_order"


def compaction_order_key(user_id: str, conversation_id: str) -> str:
    return f"conversation:{user_id}:{conversation_id}:compaction_order"


def message_data_key(user_id: str, conversation_id: str, msg_id: str) -> str:
    return f"message:{user_id}:{conversation_id}:{msg_id}"


def compaction_data_key(user_id: str, conversation_id: str, compaction_id: str) -> str:
    return f"compaction:{user_id}:{conversation_id}:{compaction_id}"


# ---- FlowTask 项目归属反向索引 -----------------------------------------------
# 设计：
#   每条会话最多归属一个 FlowTask 项目（meta.flowtask_project_id），
#   反向索引按 (user_id, project_id) 维护一个 SET<conversation_id>，
#   仅用来 O(1) 算「该项目下会话计数」。读列表仍以会话为权威源。
#
# 风险/兜底：
#   - FlowTask 项目可能被外部删除；此时本侧索引仍存指向已不存在的 project_id 的成员，
#     上层在拉项目列表时会过滤掉这种孤儿（不影响会话本身展示）。
#   - 个人项目（{uid}_personal）与普通项目一样可写入反向索引；侧栏与分配接口均允许。

def flowtask_project_conversations_key(user_id: str, project_id: str) -> str:
    return f"ftproj_conversations:{user_id}:{project_id}"


def is_personal_flowtask_project_id(user_id: str, project_id: str) -> bool:
    """与 FlowTaskServer 约定：'{user_id}_personal' 判定为个人项目。"""
    if not project_id:
        return False
    return str(project_id) == f"{user_id}_personal"


def add_conversation_to_flowtask_project(
    r: Any, user_id: str, project_id: str, conversation_id: str
) -> None:
    if not user_id or not project_id or not conversation_id:
        return
    r.sadd(flowtask_project_conversations_key(user_id, project_id), conversation_id)


def remove_conversation_from_flowtask_project(
    r: Any, user_id: str, project_id: str, conversation_id: str
) -> None:
    if not user_id or not project_id or not conversation_id:
        return
    r.srem(flowtask_project_conversations_key(user_id, project_id), conversation_id)


def count_conversations_in_flowtask_project(
    r: Any, user_id: str, project_id: str
) -> int:
    if not user_id or not project_id:
        return 0
    try:
        return int(r.scard(flowtask_project_conversations_key(user_id, project_id)) or 0)
    except Exception:
        return 0


# ---- FlowTask 项目内子文件夹（Flops 自有） -----------------------------------
# 设计：
#   每个 FlowTask 项目下可建若干文件夹（仅 Flops 概念，不与 FlowTask 同步）。
#   每条会话最多归属一个文件夹（meta.flowtask_folder_id），且该文件夹的 project_id
#   必须等于会话的 flowtask_project_id（移项目时清空 folder_id 维持不变量）。
#   v1 不支持嵌套：parent_id 始终为 null。
#
# Redis 键：
#   ftfolder:{user_id}:{folder_id}                 STRING(JSON) 文件夹元数据
#   ftfolders_by_project:{user_id}:{project_id}    SET<folder_id>      项目下的文件夹
#   ftfolder_conversations:{user_id}:{folder_id}   SET<conversation_id> 反向索引（计数）

def flowtask_folder_meta_key(user_id: str, folder_id: str) -> str:
    return f"ftfolder:{user_id}:{folder_id}"


def flowtask_folders_by_project_key(user_id: str, project_id: str) -> str:
    return f"ftfolders_by_project:{user_id}:{project_id}"


def flowtask_folder_conversations_key(user_id: str, folder_id: str) -> str:
    return f"ftfolder_conversations:{user_id}:{folder_id}"


def load_flowtask_folder(r: Any, user_id: str, folder_id: str) -> Optional[dict]:
    if not user_id or not folder_id:
        return None
    raw = _decode_redis(r.get(flowtask_folder_meta_key(user_id, folder_id)))
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def save_flowtask_folder(r: Any, user_id: str, folder: dict) -> None:
    """覆盖写入文件夹元数据（created_at / updated_at 由调用方填充）。"""
    if not isinstance(folder, dict):
        raise ValueError("folder must be dict")
    fid = str(folder.get("id") or "").strip()
    pid = str(folder.get("project_id") or "").strip()
    if not user_id or not fid or not pid:
        raise ValueError("folder missing id / project_id")
    pipe = r.pipeline(transaction=True)
    pipe.set(flowtask_folder_meta_key(user_id, fid), json.dumps(folder, ensure_ascii=False))
    pipe.sadd(flowtask_folders_by_project_key(user_id, pid), fid)
    pipe.execute()


def delete_flowtask_folder(r: Any, user_id: str, folder_id: str) -> Optional[dict]:
    """
    删除文件夹及其反向索引；返回被删除的 folder dict。
    不修改属于该文件夹的会话 meta：调用方应在调用前/后把成员会话的
    flowtask_folder_id 清掉。
    """
    folder = load_flowtask_folder(r, user_id, folder_id)
    if folder is None:
        return None
    pid = str(folder.get("project_id") or "").strip()
    pipe = r.pipeline(transaction=True)
    pipe.delete(flowtask_folder_meta_key(user_id, folder_id))
    if pid:
        pipe.srem(flowtask_folders_by_project_key(user_id, pid), folder_id)
    pipe.delete(flowtask_folder_conversations_key(user_id, folder_id))
    pipe.execute()
    return folder


def list_flowtask_folder_ids_for_project(
    r: Any, user_id: str, project_id: str
) -> List[str]:
    if not user_id or not project_id:
        return []
    raw = r.smembers(flowtask_folders_by_project_key(user_id, project_id)) or set()
    out: List[str] = []
    for x in raw:
        s = _decode_redis(x) or ""
        if s:
            out.append(s)
    return out


def list_flowtask_folders_for_project(
    r: Any, user_id: str, project_id: str
) -> List[dict]:
    """读取项目下所有文件夹（带 conversation_count）。

    排序：先按 sort_key 数值升序（用户拖拽指定）；sort_key 为 None 的历史
    folder 落在 sort 段之后，内部仍按 created_at + name 兜底。
    """
    folders: List[dict] = []
    for fid in list_flowtask_folder_ids_for_project(r, user_id, project_id):
        f = load_flowtask_folder(r, user_id, fid)
        if not isinstance(f, dict):
            try:
                r.srem(flowtask_folders_by_project_key(user_id, project_id), fid)
            except Exception:
                pass
            continue
        f = dict(f)
        f["conversation_count"] = count_conversations_in_flowtask_folder(r, user_id, fid)
        folders.append(f)

    def _sort_key(x: dict):
        sk = x.get("sort_key")
        try:
            sk_num = float(sk)
            has_sk = True
        except (TypeError, ValueError):
            sk_num = 0.0
            has_sk = False
        return (
            0 if has_sk else 1,
            sk_num,
            x.get("created_at") or "",
            x.get("name") or "",
        )

    folders.sort(key=_sort_key)
    return folders


def add_conversation_to_flowtask_folder(
    r: Any, user_id: str, folder_id: str, conversation_id: str
) -> None:
    if not user_id or not folder_id or not conversation_id:
        return
    r.sadd(flowtask_folder_conversations_key(user_id, folder_id), conversation_id)


def remove_conversation_from_flowtask_folder(
    r: Any, user_id: str, folder_id: str, conversation_id: str
) -> None:
    if not user_id or not folder_id or not conversation_id:
        return
    r.srem(flowtask_folder_conversations_key(user_id, folder_id), conversation_id)


def count_conversations_in_flowtask_folder(
    r: Any, user_id: str, folder_id: str
) -> int:
    if not user_id or not folder_id:
        return 0
    try:
        return int(
            r.scard(flowtask_folder_conversations_key(user_id, folder_id)) or 0
        )
    except Exception:
        return 0


def list_conversation_ids_in_flowtask_folder(
    r: Any, user_id: str, folder_id: str
) -> List[str]:
    if not user_id or not folder_id:
        return []
    raw = r.smembers(flowtask_folder_conversations_key(user_id, folder_id)) or set()
    out: List[str] = []
    for x in raw:
        s = _decode_redis(x) or ""
        if s:
            out.append(s)
    return out


def _strip_internal_msg_fields(msg: dict) -> dict:
    return {k: v for k, v in msg.items() if k not in INTERNAL_MSG_KEYS}


def load_merged_conversation(r: Any, conv_key: str) -> Optional[dict]:
    """读取对话，返回合并 dict（含 messages、context_summaries）。"""
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return None
    user_id, conversation_id = parsed
    if not r.exists(conv_key):
        return None
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return None
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(meta, dict):
        return None
    return _assemble_from_child_keys(r, user_id, conversation_id, meta)


def _assemble_from_child_keys(r: Any, user_id: str, conversation_id: str, meta: dict) -> dict:
    base = _meta_for_persistence(meta)
    out = dict(base)
    order_k = message_order_key(user_id, conversation_id)
    msg_ids = r.lrange(order_k, 0, -1) or []
    # 加密对话：读消息时用 K_conv 把 content_ciphertext 反解出 content
    # K_conv 不在 contextvar 里 = 调用方没解开加密对话权限，回的 content 是 sentinel 字符串
    encrypted_conv = bool(meta.get("encrypted"))
    kconv = get_active_kconv() if encrypted_conv else None
    messages: List[dict] = []
    for i, mid_raw in enumerate(msg_ids):
        mid = _decode_redis(mid_raw) or ""
        if not mid:
            continue
        mk = message_data_key(user_id, conversation_id, mid)
        blob = _decode_redis(r.get(mk))
        if not blob:
            continue
        try:
            one = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if isinstance(one, dict):
            if "_msg_index" not in one:
                one = {**one, "_msg_index": i}
            if encrypted_conv and kconv is not None:
                one = decrypt_message_for_use(one, kconv)
            elif encrypted_conv:
                # 没有 K_conv 但 conv 是加密的：
                # - 保留 content_ciphertext / tool_calls_ciphertext 原文 → Phase 1+ 前端
                #   用本机 K_user → K_conv 在 client 侧解（GET 路径不发 k_conv_wire）
                # - 同时设个 sentinel `content` 让加密体系不感知的老前端不崩
                if "content_ciphertext" in one and "content" not in one:
                    one = {**one}
                    one["content"] = "[encrypted content — needs decryption client-side]"
            messages.append(_strip_internal_msg_fields(one))
    out["messages"] = messages

    comp_k = compaction_order_key(user_id, conversation_id)
    cids = r.lrange(comp_k, 0, -1) or []
    summaries: List[dict] = []
    for cid_raw in cids:
        cid = _decode_redis(cid_raw) or ""
        if not cid:
            continue
        ck = compaction_data_key(user_id, conversation_id, cid)
        cb = _decode_redis(r.get(ck))
        if not cb:
            continue
        try:
            rec = json.loads(cb)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            summaries.append(rec)
    out["context_summaries"] = summaries
    return out


def _meta_for_persistence(meta: dict) -> dict:
    """写回根 key 前的元数据：去掉不应存放在根 key 的字段。"""
    m = dict(meta)
    m.pop("messages", None)
    m.pop("context_summaries", None)
    m.pop("storage_layout", None)
    return m


def _write_messages(
    r: Any,
    user_id: str,
    conversation_id: str,
    messages: List[Any],
    *,
    pipe: Any = None,
    encrypted: bool = False,
) -> None:
    """覆盖 message_order，按需写入 message:* 子 key。

    与早期版本不同：**不再删除 message_order 之外的 message:* 子键**——历史分支保留为
    orphan（_parent_msg_id 仍能链回），仅在 conv 级删除（delete_conversation_completely）
    时才会真删。这是 regenerate 截断后能"硬找回"老消息的兜底。

    TODO(orphan-gc): 目前 orphan 永久驻留 Redis，长期会缓慢累积冷数据。下一步在这里
    把"本次 save 之前 message_order 里被淘汰的 msg_id（含其上游断裂段）"显式登记到
    conversation:{...}:archived_branches（zset，score=丢弃时间），让将来加冷数据 GC
    时只清这个集合里超过 N 天的成员；同时把保留期写进 UI 兜底文案（让用户知道
    "误丢的 N 天内可联系开发者还原"）。

    每条消息的 _msg_id 一次定终生（已有保留；缺则用 _generate_msg_id 生成唯一 id），
    _parent_msg_id 默认按 active branch 的 messages[i-1] 推；已显式赋值则保留。

    encrypted=True 时每条 message 落盘前用 active K_conv 加密待加密字段；
    K_conv 不在也照样能落 —— 那些已经是 ciphertext 形态 / "明文+密文同在(GET 回环)"
    的消息不需要 K_conv。只有 "明文-无密文" 才需要，由 encrypt_message_for_storage
    抛错。这样 GET conv 路径里的 server 内部回环 save（如 active_skill 清理）也能跑。
    """
    exe = pipe or r
    order_k = message_order_key(user_id, conversation_id)
    kconv = get_active_kconv() if encrypted else None
    # 只清空 message_order；老 message:* 子键留着，作为 orphan
    exe.delete(order_k)

    prev_id: Optional[str] = None
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        msg_id = msg.get("_msg_id")
        if not isinstance(msg_id, str) or not msg_id:
            msg_id = _generate_msg_id()
        # parent：已显式提供则尊重；否则按 active branch 上一条算
        parent_id = msg.get("_parent_msg_id")
        if parent_id is None and idx > 0:
            parent_id = prev_id
        # 把身份字段**回写到 in-memory msg dict**，让 caller 后续在同一 messages list 上
        # 再触发的 save 也认得出这条消息（不会因 _msg_id 缺失而被 _generate_msg_id 重新发牌、
        # 老 key 沦为 orphan）。chat_stream 一次响应内会多次 save（每个 tool step 一次），
        # 早期版本没回写就每次刷新 id，每条新消息都会留下一串等长的中间 orphan。
        msg["_msg_id"] = msg_id
        msg["_msg_index"] = idx
        msg["_parent_msg_id"] = parent_id  # 首条为 None
        stored = dict(msg)
        if encrypted:
            # kconv 可能为 None：encrypt_message_for_storage 会智能跳过 "已加密 / 双在"
            # 的字段；仅当某字段是 "明文待加密" 才需要 kconv，否则才会抛 RuntimeError
            stored = encrypt_message_for_storage(stored, kconv)
        mk = message_data_key(user_id, conversation_id, msg_id)
        exe.set(mk, json.dumps(stored, ensure_ascii=False))
        exe.rpush(order_k, msg_id)
        prev_id = msg_id


def delete_conversation_completely(r: Any, conv_key: str) -> int:
    """彻底删除一个 conv：根 meta + 顺序 list + 全部 message:* / compaction:* 子键
    （含 orphan 分支）。返回删除的 redis key 数。

    用于会话级删除路径。日常 regenerate / save 不应调这个——那条路径只重写 message_order，
    orphan 子键保留，从而提供"硬找回老消息"的兜底。
    """
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return 0
    user_id, conversation_id = parsed
    deleted = 0
    msg_prefix = f"message:{user_id}:{conversation_id}:"
    comp_prefix = f"compaction:{user_id}:{conversation_id}:"
    for k in r.scan_iter(match=f"{msg_prefix}*"):
        try:
            if r.delete(k):
                deleted += 1
        except Exception:
            pass
    for k in r.scan_iter(match=f"{comp_prefix}*"):
        try:
            if r.delete(k):
                deleted += 1
        except Exception:
            pass
    for k in (
        message_order_key(user_id, conversation_id),
        compaction_order_key(user_id, conversation_id),
        conv_key,
    ):
        try:
            if r.delete(k):
                deleted += 1
        except Exception:
            pass
    return deleted


def list_all_message_ids_including_orphans(
    r: Any, user_id: str, conversation_id: str
) -> List[str]:
    """扫描某 conv 下所有 message:* 子键（含已不在 message_order 里的 orphan）的 msg_id 列表。

    供 admin / debug / 找回老消息的脚本使用；O(n) scan，请勿在热路径调。
    """
    prefix = f"message:{user_id}:{conversation_id}:"
    out: List[str] = []
    for k in r.scan_iter(match=f"{prefix}*"):
        ks = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        if ks.startswith(prefix):
            out.append(ks[len(prefix):])
    return out


def _write_compactions(
    r: Any,
    user_id: str,
    conversation_id: str,
    summaries: List[Any],
    *,
    pipe: Any = None,
) -> None:
    exe = pipe or r
    order_k = compaction_order_key(user_id, conversation_id)
    if pipe is None:
        old = r.lrange(order_k, 0, -1) or []
        for x in old:
            cid = _decode_redis(x) or ""
            if cid:
                r.delete(compaction_data_key(user_id, conversation_id, cid))
        r.delete(order_k)
    else:
        old = r.lrange(order_k, 0, -1) or []
        for x in old:
            cid = _decode_redis(x) or ""
            if cid:
                pipe.delete(compaction_data_key(user_id, conversation_id, cid))
        pipe.delete(order_k)

    for rec in summaries:
        if not isinstance(rec, dict):
            continue
        cid = rec.get("id")
        if not isinstance(cid, str) or not cid:
            continue
        exe.set(
            compaction_data_key(user_id, conversation_id, cid),
            json.dumps(rec, ensure_ascii=False),
        )
        exe.rpush(order_k, cid)


def pending_task_events_key(user_id: str, conversation_id: str) -> str:
    """后台任务完成事件的 isMeta user 注入队列。
    LIST，元素为 JSON 字符串（task_finished payload）。每次 LLM 回合开始前 drain 并追加为 isMeta user。
    """
    return f"pending_task_events:{user_id}:{conversation_id}"


def push_pending_task_event(r: Any, user_id: str, conversation_id: str, payload: Dict[str, Any]) -> None:
    """把一个 task_finished payload 排进会话的 pending 队列。"""
    if r is None or not user_id or not conversation_id or not isinstance(payload, dict):
        return
    try:
        r.rpush(
            pending_task_events_key(user_id, conversation_id),
            json.dumps(payload, ensure_ascii=False),
        )
        # 防止僵尸会话堆积太久（24h），实际命中 drain 时会清掉
        r.expire(pending_task_events_key(user_id, conversation_id), 86400)
    except Exception:
        pass


def drain_pending_task_events(r: Any, user_id: str, conversation_id: str) -> List[Dict[str, Any]]:
    """一次性取出并清空队列。drain 后不留尾巴。"""
    if r is None or not user_id or not conversation_id:
        return []
    key = pending_task_events_key(user_id, conversation_id)
    try:
        # LRANGE + DELETE 不是原子；用 pipeline 让两步紧贴
        pipe = r.pipeline(transaction=True)
        pipe.lrange(key, 0, -1)
        pipe.delete(key)
        results = pipe.execute()
        raw_list = results[0] if results else []
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for raw in raw_list or []:
        s = _decode_redis(raw)
        if not s:
            continue
        try:
            d = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


# ── P2：用户待发队列（Cursor 式）+ 用户穿插队列 ──────────────────────────────
# 待发队列：agent 在跑时用户发的消息先排这里（服务端存，多端可见），本段 run 结束后按序
# 自动作为「触发」起新 run（一次一条）。每项含 content（K_conv 加密后的密文，明文不落盘）+
# k_conv_wire（transport.pub 包的 K_conv，供自动发时服务端解出 K_conv 起 run）。


def pending_send_queue_key(user_id: str, conversation_id: str) -> str:
    return f"pending_send_queue:{user_id}:{conversation_id}"


def push_send_queue_item(
    r: Any, user_id: str, conversation_id: str, item: Dict[str, Any]
) -> Optional[str]:
    """把一条待发消息排进队尾。item 缺 id 则补一个。返回 item id。"""
    if r is None or not user_id or not conversation_id or not isinstance(item, dict):
        return None
    if not item.get("id"):
        item = {**item, "id": _generate_msg_id()}
    try:
        r.rpush(
            pending_send_queue_key(user_id, conversation_id),
            json.dumps(item, ensure_ascii=False),
        )
        r.expire(pending_send_queue_key(user_id, conversation_id), 7 * 86400)
    except Exception:
        return None
    return str(item.get("id"))


def list_send_queue_items(r: Any, user_id: str, conversation_id: str) -> List[Dict[str, Any]]:
    """列出待发队列（保持 FIFO 顺序）。"""
    if r is None or not user_id or not conversation_id:
        return []
    try:
        raws = r.lrange(pending_send_queue_key(user_id, conversation_id), 0, -1) or []
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for raw in raws:
        s = _decode_redis(raw)
        if not s:
            continue
        try:
            d = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def remove_send_queue_item(
    r: Any, user_id: str, conversation_id: str, item_id: str
) -> Optional[Dict[str, Any]]:
    """按 id 移除一条待发消息并返回它；找不到返回 None。"""
    if r is None or not user_id or not conversation_id or not item_id:
        return None
    key = pending_send_queue_key(user_id, conversation_id)
    try:
        raws = r.lrange(key, 0, -1) or []
    except Exception:
        return None
    for raw in raws:
        s = _decode_redis(raw)
        if not s:
            continue
        try:
            d = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict) and str(d.get("id")) == str(item_id):
            try:
                r.lrem(key, 1, raw)
            except Exception:
                pass
            return d
    return None


def pop_send_queue_head(r: Any, user_id: str, conversation_id: str) -> Optional[Dict[str, Any]]:
    """弹出队首一条（自动发用）。空返回 None。"""
    if r is None or not user_id or not conversation_id:
        return None
    try:
        raw = r.lpop(pending_send_queue_key(user_id, conversation_id))
    except Exception:
        return None
    if not raw:
        return None
    s = _decode_redis(raw)
    if not s:
        return None
    try:
        d = json.loads(s)
    except json.JSONDecodeError:
        return None
    return d if isinstance(d, dict) else None


def pending_user_injection_key(user_id: str, conversation_id: str) -> str:
    """用户穿插队列：点「立刻穿插」后排这里，活跃 run 的 tool-loop 边界 drain 成 role=user /
    arrival=injection 的真实消息喂进当前 run。元素 JSON 含 content（密文/明文）+ flops_refs 等。"""
    return f"pending_user_injection:{user_id}:{conversation_id}"


def push_user_injection(r: Any, user_id: str, conversation_id: str, payload: Dict[str, Any]) -> None:
    if r is None or not user_id or not conversation_id or not isinstance(payload, dict):
        return
    try:
        r.rpush(
            pending_user_injection_key(user_id, conversation_id),
            json.dumps(payload, ensure_ascii=False),
        )
        r.expire(pending_user_injection_key(user_id, conversation_id), 86400)
    except Exception:
        pass


def drain_user_injections(r: Any, user_id: str, conversation_id: str) -> List[Dict[str, Any]]:
    """一次性取出并清空用户穿插队列。"""
    if r is None or not user_id or not conversation_id:
        return []
    key = pending_user_injection_key(user_id, conversation_id)
    try:
        pipe = r.pipeline(transaction=True)
        pipe.lrange(key, 0, -1)
        pipe.delete(key)
        results = pipe.execute()
        raw_list = results[0] if results else []
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for raw in raw_list or []:
        s = _decode_redis(raw)
        if not s:
            continue
        try:
            d = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def pop_root_meta_skill_user_injection(r: Any, conv_key: str) -> Optional[str]:
    """
    从会话根 meta JSON 读出并移除 active_skill_user_injection，同时清空 active_skill_prompt。
    不读写 message 子 key，避免在 chat_stream 已追加 tool 消息但尚未 save 时，用旧 messages 覆盖 Redis。
    """
    if not r.exists(conv_key):
        return None
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return None
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(meta, dict):
        return None
    inj = meta.pop("active_skill_user_injection", None)
    meta["active_skill_prompt"] = ""
    r.set(conv_key, json.dumps(meta, ensure_ascii=False))
    if inj is None:
        return None
    s = str(inj).strip()
    return s if s else None


def save_merged_conversation(r: Any, conv_key: str, merged: dict) -> None:
    """将合并态对话写回 Redis（根 meta + 分条 message + compaction）。"""
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        raise ValueError(f"invalid conversation key: {conv_key}")
    user_id, conversation_id = parsed
    messages = merged.get("messages")
    if not isinstance(messages, list):
        messages = []
    summaries = merged.get("context_summaries")
    if not isinstance(summaries, list):
        summaries = []

    meta = _meta_for_persistence(merged)
    meta["message_count"] = len([m for m in messages if isinstance(m, dict)])
    encrypted = bool(meta.get("encrypted"))
    # 加密对话的 title 也走 K_conv 加密：跟 message 字段同形态（plain → ct + sentinel；
    # GET 回环 plain+ct 都在则丢 plain；K_conv 缺 + plain-only 则保持原状不抛）
    if encrypted:
        _encrypt_conv_meta_string_field(meta, "title")
    pipe = r.pipeline(transaction=True)
    _write_messages(r, user_id, conversation_id, messages, pipe=pipe, encrypted=encrypted)
    _write_compactions(r, user_id, conversation_id, summaries, pipe=pipe)
    pipe.set(conv_key, json.dumps(meta, ensure_ascii=False))
    pipe.execute()


def _encrypt_conv_meta_string_field(meta: dict, field: str) -> None:
    """加密对话 meta 里的 string 字段：plain → field_ciphertext (base64) + plain=sentinel。
    幂等；K_conv 缺时只在已有 ct 时收尾（drop plain sentinel 留 ct），别的状态原样。"""
    import base64
    from data_crypto.aes import aes_gcm_encrypt
    ct_key = f"{field}_ciphertext"
    sentinel = f"[encrypted {field}]"
    has_plain = field in meta and meta[field] not in (None, "", sentinel)
    has_ct = ct_key in meta and meta[ct_key]
    if has_plain and has_ct:
        meta[field] = sentinel  # GET 回环 save：drop plain，保留密文
        return
    if has_ct and not has_plain:
        meta[field] = sentinel  # 已加密：plain 字段 always sentinel
        return
    if not has_plain:
        return
    kconv = get_active_kconv()
    if kconv is None:
        return  # 老数据 / 无 K_conv 时：不强加密；保持明文（避免 GET 路径 save 失败）
    plain = meta[field]
    blob = aes_gcm_encrypt(json.dumps(plain, ensure_ascii=False).encode("utf-8"), kconv)
    meta[ct_key] = base64.b64encode(blob).decode("ascii")
    meta[field] = sentinel


def create_empty_conversation(
    r: Any,
    user_id: str,
    conversation_id: str,
    meta_fields: dict,
) -> None:
    """新建会话（无消息、无压缩归档）。"""
    conv_key = conversation_meta_key(user_id, conversation_id)
    meta = _meta_for_persistence(dict(meta_fields))
    meta["message_count"] = 0
    pipe = r.pipeline(transaction=True)
    order_k = message_order_key(user_id, conversation_id)
    comp_k = compaction_order_key(user_id, conversation_id)
    pipe.delete(order_k)
    pipe.delete(comp_k)
    pipe.set(conv_key, json.dumps(meta, ensure_ascii=False))
    pipe.execute()


def read_message_count_only(r: Any, conv_key: str) -> int:
    """列表页用：不加载全部 message body。"""
    parsed = parse_conversation_key(conv_key)
    if not parsed or not r.exists(conv_key):
        return 0
    uid, cid = parsed
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return 0
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return 0
    if not isinstance(meta, dict):
        return 0
    mc = meta.get("message_count")
    if isinstance(mc, int) and mc >= 0:
        return mc
    try:
        return int(r.llen(message_order_key(uid, cid)) or 0)
    except Exception:
        return 0


def list_conversation_root_keys(r: Any) -> List[str]:
    """返回 conversation:uid:cid 形式的根 key（排除 message_order 等子 key）。"""
    out: List[str] = []
    for k in r.scan_iter(match="conversation:*"):
        ks = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        if ks.count(":") != 2:
            continue
        out.append(ks)
    return sorted(out)


def update_root_meta_active_summary_id(
    r: Any,
    conv_key: str,
    new_active_id: Optional[str],
) -> bool:
    """
    仅更新根 meta 的 active_context_summary_id 字段（不动 messages / compactions）。
    用于 repair 等只想改这一个字段的场景，避免与并发主请求互相覆盖 message:* 子键。
    返回是否实际写入（值未变化时为 False）。
    """
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return False
    if not r.exists(conv_key):
        return False
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return False
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(meta, dict):
        return False
    cur = meta.get("active_context_summary_id")
    if cur == new_active_id:
        return False
    meta["active_context_summary_id"] = new_active_id
    r.set(conv_key, json.dumps(meta, ensure_ascii=False))
    return True


def append_compaction_record_and_set_active(
    r: Any,
    conv_key: str,
    *,
    record: dict,
    prune_above_exclusive_end: int,
    new_active_id: Optional[str],
) -> bool:
    """
    增量追加一条 compaction 归档（compaction:{...} key + RPUSH compaction_order）；
    同时 prune 掉 covers_exclusive_end > prune_above_exclusive_end 的更激进归档；
    最后更新根 meta 的 active_context_summary_id。

    **不写** message:* / message_order，避免与并发主请求互相覆盖造成消息丢失。
    返回是否成功写入。
    """
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return False
    user_id, conversation_id = parsed
    if not isinstance(record, dict):
        return False
    cid = record.get("id")
    if not isinstance(cid, str) or not cid:
        return False
    if not r.exists(conv_key):
        return False
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return False
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(meta, dict):
        return False

    order_k = compaction_order_key(user_id, conversation_id)
    prune_ids: List[str] = []
    cids_raw = r.lrange(order_k, 0, -1) or []
    for x in cids_raw:
        old_cid = _decode_redis(x) or ""
        if not old_cid:
            continue
        ck = compaction_data_key(user_id, conversation_id, old_cid)
        cb = _decode_redis(r.get(ck))
        if not cb:
            continue
        try:
            old_rec = json.loads(cb)
        except json.JSONDecodeError:
            continue
        ee = old_rec.get("covers_exclusive_end") if isinstance(old_rec, dict) else None
        if isinstance(ee, int) and ee > prune_above_exclusive_end:
            prune_ids.append(old_cid)

    pipe = r.pipeline(transaction=True)
    new_ck = compaction_data_key(user_id, conversation_id, cid)
    pipe.set(new_ck, json.dumps(record, ensure_ascii=False))
    pipe.rpush(order_k, cid)
    for old_cid in prune_ids:
        pipe.lrem(order_k, 0, old_cid)
        pipe.delete(compaction_data_key(user_id, conversation_id, old_cid))
    meta["active_context_summary_id"] = new_active_id
    pipe.set(conv_key, json.dumps(meta, ensure_ascii=False))
    pipe.execute()
    return True

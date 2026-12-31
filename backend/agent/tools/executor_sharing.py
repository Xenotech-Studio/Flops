"""执行端共享 —— 「这台机器我能不能用、用的是谁的、事件该回给谁」。

主账号（机器以它登录、执行端 WebSocket 认证成它）可以把自己名下**在线或有记录的离线**执行端
授权给另一个账号。被授权方把它当成自己的执行端来用，只是：

* 对外的 device_id 是**组合 id** ``<device_id>@shared:<owner_user_id>``（见 :func:`compose_shared_id`）。
  执行端看到的永远是原始 device_id；服务端在查注册信息 / 找 WebSocket 时把组合 id 翻译回
  ``(owner, device_id)``。组合 id 让「自己也有同名 device_id」（同一台机器先后登录过两个账号）
  不会撞车，也让前端 / 模型看到的 id 自带「这是共享来的」语义。
* 列表 / API 返回带 ``shared: true`` 与 ``owner_user_id``。
* 浏览器能力首版不共享：共享设备的 capabilities 里摘掉 ``executor.browser*``，下发层再兜一道拒绝。
* **不能转授**：授权接口只认 :func:`executor_directory.load_owned_device` 成功的设备，组合 id 永远
  不是「自己的」。

授权按 ``(owner, device_id)`` 记，而不是按物理机器：机器换号登录后，这台机器在新账号下注册成
另一条 ``local_executor:{new}:{did}``，旧授权指向的 ``(owner, did)`` 连接不再存在，自然失效。

事件路由（执行端 → 服务端）
--------------------------
执行端 WebSocket 认证的是**主账号**，它回传的 ``task_started`` / ``task_finished`` 里的
conversation_id 却可能属于被授权方。路由必须由**服务端自己记的账**决定，不能信执行端：
派发时登记 ``executor_task_actor:{owner}:{did}:{task_id}`` → 发起账号；收到事件按它路由，
事件的对话必须与账上一致。查不到账的事件留在主人自己的命名空间（不按对话猜归属）。

对话密钥（用户确认的设计）
--------------------------
被授权方的加密对话在共享设备上跑后台命令或需要唤醒的子 agent 时，服务端把**这一个对话**的 K_conv 随 run_tool 下发，
执行端在本地内存里临时保存，任务完成时用服务端传输公钥包成 ``k_conv_wire`` 回传，服务端据此
唤醒对话。**不下发被授权方的 K_user**（账号总密钥），也不下发 K_agent。

因为钥匙来自别人的机器，服务端收到时必须核对它就是当初下发的那把：派发时在任务账里存
``sha256(nonce ‖ K_conv)``，收到 wire 解开后比对，不一致就当没带钥匙（不唤醒、不写入）。
任务账里只有摘要，没有钥匙。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

from agent.tools.executor_directory import (
    DEVICE_NAME_MAX_LEN,
    device_key,
    devices_set_key,
    load_owned_device,
)

SHARED_MARK = "@shared:"

#: 执行端声明支持「对话密钥本地暂存」的能力位（新 Core 才有）。
CONV_KEY_ESCROW_CAPABILITY = "executor.keys.conv_escrow.v1"
SUBAGENT_KEY_ESCROW_CAPABILITY = "executor.keys.subagent_escrow.v1"

#: 共享设备上不开放的能力前缀（浏览器、桌面控制与本机系统终端应用唤起均不共享）。
SHARED_BLOCKED_CAPABILITY_PREFIXES: Tuple[str, ...] = (
    "executor.browser",
    "executor.computer_use",
    "executor.terminal.system_app",
)

#: 任务账 TTL：后台任务可能跑很久；与子 agent keystash 同为 7 天。
TASK_ACTOR_TTL_SECONDS = 7 * 24 * 3600
#: 「这台设备上被授权方用过的对话」账 TTL（每次派发续期）。
SHARED_CONV_TTL_SECONDS = 30 * 24 * 3600

KEY_CUSTODY_NOTICE = (
    "共享执行端上运行的命令、文件和输出对机器主人可见；加密对话在这台机器上跑后台任务时，"
    "该对话的解密密钥会临时保存在这台机器上（仅该对话，不含账号主密钥），机器主人有能力获取它，也能修改自己设备上已派发任务的输出和完成状态。"
)


def _s(v: Any) -> str:
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("utf-8", errors="replace").strip()
    return str(v or "").strip()


# ── 组合 id ──────────────────────────────────────────────────────────────────


def compose_shared_id(owner_user_id: str, device_id: str) -> str:
    return f"{device_id}{SHARED_MARK}{owner_user_id}"


def parse_shared_id(value: Any) -> Optional[Tuple[str, str]]:
    """``<did>@shared:<owner>`` → ``(owner, did)``；不是组合 id 返回 None。

    只做语法拆分，**不代表有权**；有没有权看 :func:`resolve_ref`。
    """
    s = _s(value)
    idx = s.find(SHARED_MARK)
    if idx <= 0:
        return None
    did = s[:idx]
    owner = s[idx + len(SHARED_MARK):]
    if not did or not owner:
        return None
    return owner, did


def is_shared_id(value: Any) -> bool:
    return parse_shared_id(value) is not None


# ── 授权存储 ────────────────────────────────────────────────────────────────


def share_key(owner_user_id: str, device_id: str) -> str:
    """HASH grantee_user_id → JSON{granted_at}。授权的唯一判据。"""
    return f"executor_share:{owner_user_id}:{device_id}"


def shared_with_key(grantee_user_id: str) -> str:
    """SET ``owner|device_id``：被授权方的反查索引（可能有陈旧项，读时以 share_key 为准）。"""
    return f"executor_shared_with:{grantee_user_id}"


def shared_alias_key(grantee_user_id: str) -> str:
    """HASH ``[owner,device_id]`` → 个人备注名（按被共享人+设备隔离，不改主人设备记录）。"""
    return f"executor_shared_alias:{grantee_user_id}"


def validate_shared_device_alias(raw: Any) -> str:
    """校验共享设备的个人备注：空串 / 空白 / None 归一化为 ``""``（表示清除备注，回退设备主人名）。"""
    if raw is None:
        return ""
    name = str(raw).strip()
    if len(name) > DEVICE_NAME_MAX_LEN:
        raise ValueError(f"device_name too long (max {DEVICE_NAME_MAX_LEN})")
    return name


def get_shared_device_alias(
    r: Any, grantee_user_id: str, owner_user_id: str, device_id: str
) -> str:
    if r is None or not grantee_user_id or not owner_user_id or not device_id:
        return ""
    try:
        return _s(
            r.hget(
                shared_alias_key(grantee_user_id),
                _shared_with_member(owner_user_id, device_id),
            )
        )
    except Exception:
        return ""


def list_shared_device_aliases(r: Any, grantee_user_id: str) -> Dict[Tuple[str, str], str]:
    if r is None or not grantee_user_id:
        return {}
    try:
        raw: Dict[Any, Any] = r.hgetall(shared_alias_key(grantee_user_id)) or {}
    except Exception:
        return {}
    out: Dict[Tuple[str, str], str] = {}
    for k, v in raw.items():
        parsed = _parse_shared_with_member(k)
        if parsed is None:
            continue
        alias = _s(v)
        if alias:
            out[parsed] = alias
    return out


def clear_shared_device_alias(
    r: Any, grantee_user_id: str, owner_user_id: str, device_id: str
) -> bool:
    if r is None or not grantee_user_id or not owner_user_id or not device_id:
        return False
    try:
        removed = int(
            r.hdel(
                shared_alias_key(grantee_user_id),
                _shared_with_member(owner_user_id, device_id),
            )
            or 0
        )
        return removed > 0
    except Exception:
        return False


def set_shared_device_alias(
    r: Any,
    grantee_user_id: str,
    owner_user_id: str,
    device_id: str,
    raw_alias: Any,
) -> str:
    """设置或清除被共享人对 ``(owner, device_id)`` 的个人备注。

    仅在当前仍拥有有效共享授权时允许写入或清除；空串表示清除备注（回退设备主人名）。
    """
    alias = validate_shared_device_alias(raw_alias)
    if not is_granted(r, owner_user_id, device_id, grantee_user_id):
        raise PermissionError("shared device access denied or revoked")
    key = shared_alias_key(grantee_user_id)
    field = _shared_with_member(owner_user_id, device_id)
    if not alias:
        r.hdel(key, field)
        return ""
    r.hset(key, field, alias)
    return alias


def _shared_with_member(owner_user_id: str, device_id: str) -> str:
    return json.dumps([owner_user_id, device_id], separators=(",", ":"))


def _parse_shared_with_member(raw: Any) -> Optional[Tuple[str, str]]:
    try:
        val = json.loads(_s(raw))
    except Exception:
        return None
    if not isinstance(val, list):
        return None
    items = cast(List[Any], val)
    if len(items) != 2:
        return None
    owner, did = _s(items[0]), _s(items[1])
    if not owner or not did:
        return None
    return owner, did


def is_granted(r: Any, owner_user_id: str, device_id: str, grantee_user_id: str) -> bool:
    if r is None or not owner_user_id or not device_id or not grantee_user_id:
        return False
    if owner_user_id == grantee_user_id:
        return False
    try:
        return bool(r.hexists(share_key(owner_user_id, device_id), grantee_user_id))
    except Exception:
        return False


def grant_version(r: Any, owner_user_id: str, device_id: str, grantee_user_id: str) -> str | None:
    """The persisted grant record changes on re-grant and is stable on repeat grant."""
    if r is None or owner_user_id == grantee_user_id:
        return None
    return _s(r.hget(share_key(owner_user_id, device_id), grantee_user_id)) or None


def grant(r: Any, owner_user_id: str, device_id: str, grantee_user_id: str) -> Dict[str, Any]:
    """登记授权（幂等：已存在则保留原 granted_at）。调用方负责先校验 owner 拥有设备。"""
    if owner_user_id == grantee_user_id:
        raise ValueError("cannot share a device with yourself")
    key = share_key(owner_user_id, device_id)
    existing = None
    try:
        existing = r.hget(key, grantee_user_id)
    except Exception:
        existing = None
    if existing:
        try:
            rec = json.loads(_s(existing))
            if isinstance(rec, dict):
                return cast(Dict[str, Any], rec)
        except Exception:
            pass
    rec = {"granted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "issued_at": time.time()}
    r.hset(key, grantee_user_id, json.dumps(rec))
    r.sadd(shared_with_key(grantee_user_id), _shared_with_member(owner_user_id, device_id))
    return rec


def revoke(r: Any, owner_user_id: str, device_id: str, grantee_user_id: str) -> bool:
    """撤权；返回之前是否存在授权。"""
    removed = int(r.hdel(share_key(owner_user_id, device_id), grantee_user_id) or 0)
    try:
        r.srem(shared_with_key(grantee_user_id), _shared_with_member(owner_user_id, device_id))
    except Exception:
        pass
    try:
        clear_shared_device_alias(r, grantee_user_id, owner_user_id, device_id)
    except Exception:
        pass
    return removed > 0


def list_grantees(r: Any, owner_user_id: str, device_id: str) -> List[Dict[str, Any]]:
    try:
        raw: Dict[Any, Any] = r.hgetall(share_key(owner_user_id, device_id)) or {}
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for k, v in raw.items():
        uid = _s(k)
        if not uid:
            continue
        rec: Dict[str, Any] = {}
        try:
            parsed = json.loads(_s(v))
            if isinstance(parsed, dict):
                rec = cast(Dict[str, Any], parsed)
        except Exception:
            rec = {}
        out.append({"user_id": uid, "granted_at": rec.get("granted_at") or ""})
    out.sort(key=lambda x: str(x.get("granted_at") or ""))
    return out


def list_shared_refs(r: Any, grantee_user_id: str) -> List[Tuple[str, str]]:
    """被授权方当前**仍有效**的 ``(owner, device_id)``；陈旧反查项顺手摘掉。"""
    if r is None or not grantee_user_id:
        return []
    try:
        members = r.smembers(shared_with_key(grantee_user_id)) or ()
    except Exception:
        return []
    out: List[Tuple[str, str]] = []
    for m in members:
        parsed = _parse_shared_with_member(m)
        if parsed is None:
            continue
        owner, did = parsed
        if is_granted(r, owner, did, grantee_user_id):
            out.append((owner, did))
        else:
            try:
                r.srem(shared_with_key(grantee_user_id), m)
            except Exception:
                pass
    out.sort()
    return out


#: 每个主账号每分钟最多授权次数。
SHARE_WRITE_LIMIT = (20, 60)
#: 每个主账号 10 分钟内「查无此账号」次数上限：授权接口顺带能探测账号是否存在，限住枚举。
SHARE_LOOKUP_MISS_LIMIT = (10, 600)


def _rl_key(bucket: str, owner_user_id: str, window: int) -> str:
    return f"executor_share_rl:{bucket}:{owner_user_id}:{int(time.time() // window)}"


def rate_limit_exceeded(r: Any, bucket: str, owner_user_id: str, limit: int, window: int, *, consume: bool = True) -> bool:
    """固定窗口计数。``consume=False`` 只查不计。Redis 不可用时放行（不因限频把功能打挂）。"""
    if r is None or not owner_user_id:
        return False
    key = _rl_key(bucket, owner_user_id, window)
    try:
        if not consume:
            return int(r.get(key) or 0) >= limit
        with r.pipeline() as pipe:
            n, _ = pipe.incr(key).expire(key, window + 5).execute()
        return int(n) > limit
    except Exception:
        return False


def user_exists(r: Any, user_id: str) -> bool:
    if r is None or not user_id:
        return False
    try:
        return bool(r.exists(f"user:{user_id}"))
    except Exception:
        return False


# ── 访问解析 ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ExecRef:
    """一次执行端访问的解析结果。

    ``owner`` / ``device_id``：真实命名空间（查 Redis、找 WebSocket 用）。
    ``public_id``：调用方看到 / 传进来的 id（自己的设备 = device_id；共享设备 = 组合 id）。
    ``actor``：发起这次访问的账号（对话、通知归它）。
    """

    actor: str
    owner: str
    device_id: str
    public_id: str
    shared: bool


def resolve_ref(r: Any, acting_user_id: str, device_id: str) -> ExecRef:
    """把调用方给的 device_id 解析到真实命名空间。

    组合 id 且授权有效 → 主账号命名空间；其余一律留在调用方自己的命名空间
    （未授权的组合 id 因此落到一个不存在的 key 上，表现为「未注册 / 离线」，不泄漏存在性）。
    """
    did = _s(device_id)
    parsed = parse_shared_id(did)
    if parsed is not None:
        owner, raw = parsed
        if owner != acting_user_id and is_granted(r, owner, raw, acting_user_id):
            return ExecRef(acting_user_id, owner, raw, did, True)
    return ExecRef(acting_user_id, acting_user_id, did, did, False)


def record_key(r: Any, acting_user_id: str, device_id: str) -> str:
    ref = resolve_ref(r, acting_user_id, device_id)
    return device_key(ref.owner, ref.device_id)


def filter_shared_capabilities(caps: Any) -> List[str]:
    if not isinstance(caps, list):
        return []
    out: List[str] = []
    for c in cast(List[Any], caps):
        s = _s(c)
        if s and not any(s.startswith(p) for p in SHARED_BLOCKED_CAPABILITY_PREFIXES):
            out.append(s)
    return out


def decorate_shared(
    payload: Dict[str, Any],
    owner_user_id: str,
    device_id: str,
    *,
    alias: Optional[str] = None,
) -> Dict[str, Any]:
    """主账号的注册信息 → 被授权方视角（组合 id、shared 标记、个人备注、摘掉不共享的能力）。"""
    out = dict(payload)
    owner_name = _s(payload.get("device_name"))
    clean_alias = _s(alias)
    out["device_id"] = compose_shared_id(owner_user_id, device_id)
    out["raw_device_id"] = device_id
    out["shared"] = True
    out["owner_user_id"] = owner_user_id
    out["user_id"] = owner_user_id
    out["owner_device_name"] = owner_name
    out["personal_device_name"] = clean_alias
    out["device_name"] = clean_alias or owner_name
    out["capabilities"] = filter_shared_capabilities(payload.get("capabilities"))
    out["key_custody_notice"] = KEY_CUSTODY_NOTICE
    return out


def load_record(r: Any, acting_user_id: str, device_id: str) -> Optional[Dict[str, Any]]:
    """读一台调用方**有权使用**的执行端注册信息（自己的或共享来的）；无权 / 不存在 → None。

    共享设备返回 :func:`decorate_shared` 之后的视图（附带当前用户的个人备注）。
    """
    ref = resolve_ref(r, acting_user_id, device_id)
    payload = load_owned_device(r, ref.owner, ref.device_id)
    if payload is None:
        return None
    if ref.shared:
        alias = get_shared_device_alias(r, acting_user_id, ref.owner, ref.device_id)
        return decorate_shared(payload, ref.owner, ref.device_id, alias=alias)
    return payload


def list_shared_devices(
    r: Any, grantee_user_id: str, online_state: Callable[[Dict[str, Any]], Dict[str, Any]]
) -> List[Dict[str, Any]]:
    refs = list_shared_refs(r, grantee_user_id)
    if not refs:
        return []
    aliases = list_shared_device_aliases(r, grantee_user_id)
    out: List[Dict[str, Any]] = []
    for owner, did in refs:
        payload = load_owned_device(r, owner, did)
        if payload is None:
            continue
        merged = decorate_shared(payload, owner, did, alias=aliases.get((owner, did), ""))
        merged.update(online_state(payload))
        out.append(merged)
    return out


def owner_has_device(r: Any, owner_user_id: str, device_id: str) -> bool:
    try:
        return bool(r.sismember(devices_set_key(owner_user_id), device_id))
    except Exception:
        return False


# ── 任务账 / 事件路由 ────────────────────────────────────────────────────────


def task_actor_key(owner_user_id: str, device_id: str, task_id: str) -> str:
    return f"executor_task_actor:{owner_user_id}:{device_id}:{task_id}"


def shared_convs_key(owner_user_id: str, device_id: str) -> str:
    """HASH conversation_id → actor：这台设备上被授权方派发过任务的对话。"""
    return f"executor_shared_convs:{owner_user_id}:{device_id}"


def shared_actors_key(owner_user_id: str, device_id: str) -> str:
    """SET actor：在这台设备上派发过任务的被授权方（对账 / 掉线熄灯时要逐个处理）。"""
    return f"executor_shared_actors:{owner_user_id}:{device_id}"


def actor_tasks_key(owner_user_id: str, device_id: str, actor_user_id: str) -> str:
    """SET task_id：某被授权方在这台设备上派发过的任务（撤权时通知执行端丢弃这些任务的对话密钥）。"""
    return f"executor_shared_tasks:{owner_user_id}:{device_id}:{actor_user_id}"


def kconv_digest(nonce_hex: str, kconv: bytes) -> str:
    return hashlib.sha256(bytes.fromhex(nonce_hex) + bytes(kconv)).hexdigest()


def new_kconv_check(kconv: bytes) -> Dict[str, str]:
    nonce = os.urandom(16).hex()
    return {"kconv_nonce": nonce, "kconv_digest": kconv_digest(nonce, kconv)}


def verify_kconv(record: Optional[Dict[str, Any]], kconv: Optional[bytes]) -> bool:
    if not record or not kconv:
        return False
    nonce = _s(record.get("kconv_nonce"))
    digest = _s(record.get("kconv_digest"))
    if not nonce or not digest:
        return False
    try:
        return hmac.compare_digest(kconv_digest(nonce, kconv), digest)
    except Exception:
        return False


def record_shared_dispatch(
    r: Any,
    ref: ExecRef,
    task_id: str,
    conversation_id: str,
    *,
    kconv_check: Optional[Dict[str, str]] = None,
    task_level: bool = True,
) -> bool:
    """共享设备派发时登记任务账。异步派发必须先成功记账。

    ``task_level=False``（不会产生异步事件的同步工具调用）只续期「对话 → 发起方」账，
    不为每次读文件之类的调用各写一条 7 天的任务账。
    """
    if r is None or not ref.shared or not task_id:
        return False
    if not task_level:
        if conversation_id:
            try:
                ck = shared_convs_key(ref.owner, ref.device_id)
                r.hset(ck, conversation_id, ref.actor)
                r.expire(ck, SHARED_CONV_TTL_SECONDS)
                r.sadd(shared_actors_key(ref.owner, ref.device_id), ref.actor)
                r.expire(shared_actors_key(ref.owner, ref.device_id), SHARED_CONV_TTL_SECONDS)
            except Exception:
                return False
        return True
    rec: Dict[str, Any] = {
        "actor": ref.actor,
        "conversation_id": conversation_id or "",
        "public_device_id": ref.public_id,
        "created_at": time.time(),
    }
    if kconv_check:
        rec.update(kconv_check)
    try:
        with r.pipeline() as pipe:
            pipe.set(task_actor_key(ref.owner, ref.device_id, task_id), json.dumps(rec), ex=TASK_ACTOR_TTL_SECONDS)
            actors = shared_actors_key(ref.owner, ref.device_id)
            pipe.sadd(actors, ref.actor).expire(actors, SHARED_CONV_TTL_SECONDS)
            tk = actor_tasks_key(ref.owner, ref.device_id, ref.actor)
            pipe.sadd(tk, task_id).expire(tk, TASK_ACTOR_TTL_SECONDS)
            if conversation_id:
                ck = shared_convs_key(ref.owner, ref.device_id)
                pipe.hset(ck, conversation_id, ref.actor).expire(ck, SHARED_CONV_TTL_SECONDS)
            pipe.execute()
    except Exception:
        return False
    return True


def dispatch_may_emit_events(tool_name: str, arguments: Any) -> bool:
    """这次下发是否可能在之后产生脱离本次调用的事件（task_started / task_finished / 子 agent 回执）。"""
    name = str(tool_name or "")
    if name.startswith("subagent_") or "agent" in name:
        return True
    if isinstance(arguments, dict) and bool(cast(Dict[str, Any], arguments).get("background")):
        return True
    return False


def load_task_actor(r: Any, owner_user_id: str, device_id: str, task_id: str) -> Optional[Dict[str, Any]]:
    if r is None or not task_id:
        return None
    try:
        raw = r.get(task_actor_key(owner_user_id, device_id, task_id))
    except Exception:
        return None
    if not raw:
        return None
    try:
        val = json.loads(_s(raw))
    except Exception:
        return None
    return cast(Dict[str, Any], val) if isinstance(val, dict) else None


@dataclass(frozen=True)
class EventRoute:
    """执行端回传事件该落到谁头上。

    ``user_id`` / ``device_id``：目标账号与它视角下的设备 id（共享时是组合 id）。
    ``shared``：是否是被授权方的任务；``granted``：此刻授权是否仍有效。
    ``task_record``：任务账（含 K_conv 校验摘要），只有按任务账命中时才有。
    """

    user_id: str
    device_id: str
    shared: bool
    granted: bool
    task_record: Optional[Dict[str, Any]]


def task_grant_active(r: Any, owner: str, device_id: str, record: Dict[str, Any]) -> bool:
    """A new grant never re-enables wake-ups for tasks from a revoked grant."""
    try:
        grant = json.loads(_s(r.hget(share_key(owner, device_id), record["actor"])))
        return float(record.get("created_at") or 0) >= float(grant.get("issued_at") or 0)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    except Exception:
        return False


def route_event(
    r: Any, owner_user_id: str, device_id: str, task_id: str, conversation_id: str
) -> EventRoute:
    """决定一条执行端事件的归属。默认归主账号（与改动前行为一致）。

    只认服务端派发时记的任务账，且事件里的对话必须与账上那条**完全一致**：机器主人的执行端
    能编造任意 task_id / conversation_id，若按「这台机器上被授权方用过的对话」兜底，就能往
    被授权方的对话里塞凭空捏造的完成事件。共享回执必须对应服务端下发的 run_tool。
    查不到账的事件留在主人自己的命名空间：最多弄脏主人自己的数据。
    """
    rec = load_task_actor(r, owner_user_id, device_id, task_id) if task_id else None
    if rec is not None:
        actor = _s(rec.get("actor"))
        rec_conv = _s(rec.get("conversation_id"))
        if actor and actor != owner_user_id and rec_conv and rec_conv == _s(conversation_id):
            return EventRoute(
                actor,
                _s(rec.get("public_device_id")) or compose_shared_id(owner_user_id, device_id),
                True,
                task_grant_active(r, owner_user_id, device_id, rec),
                rec,
            )
    return EventRoute(owner_user_id, device_id, False, True, None)


def actor_conversation_ids(r: Any, owner_user_id: str, device_id: str, actor_user_id: str) -> List[str]:
    """被授权方在这台设备上派发过任务的对话（用于把整机任务列表收窄到他自己的）。"""
    try:
        raw: Dict[Any, Any] = r.hgetall(shared_convs_key(owner_user_id, device_id)) or {}
    except Exception:
        return []
    return sorted({_s(k) for k, v in raw.items() if _s(v) == actor_user_id and _s(k)})


def shared_actors(r: Any, owner_user_id: str, device_id: str) -> List[str]:
    try:
        members = r.smembers(shared_actors_key(owner_user_id, device_id)) or ()
    except Exception:
        return []
    return sorted({_s(m) for m in members if _s(m)})


def actor_task_ids(r: Any, owner_user_id: str, device_id: str, actor_user_id: str) -> List[str]:
    try:
        members = r.smembers(actor_tasks_key(owner_user_id, device_id, actor_user_id)) or ()
    except Exception:
        return []
    return sorted({_s(m) for m in members if _s(m)})


def forget_actor_conversations(r: Any, owner_user_id: str, device_id: str, actor_user_id: str) -> None:
    """撤权：摘掉按对话兜底的路由（任务账保留到 TTL，已启动任务的完成事件仍能回到发起方）。"""
    try:
        ck = shared_convs_key(owner_user_id, device_id)
        raw: Dict[Any, Any] = r.hgetall(ck) or {}
        stale = [k for k, v in raw.items() if _s(v) == actor_user_id]
        if stale:
            r.hdel(ck, *stale)
    except Exception:
        pass


__all__ = [
    "SHARED_MARK",
    "CONV_KEY_ESCROW_CAPABILITY",
    "SUBAGENT_KEY_ESCROW_CAPABILITY",
    "task_grant_active",
    "SHARED_BLOCKED_CAPABILITY_PREFIXES",
    "KEY_CUSTODY_NOTICE",
    "ExecRef",
    "EventRoute",
    "compose_shared_id",
    "parse_shared_id",
    "is_shared_id",
    "share_key",
    "shared_with_key",
    "shared_alias_key",
    "validate_shared_device_alias",
    "get_shared_device_alias",
    "list_shared_device_aliases",
    "set_shared_device_alias",
    "clear_shared_device_alias",
    "is_granted",
    "grant",
    "revoke",
    "list_grantees",
    "list_shared_refs",
    "user_exists",
    "rate_limit_exceeded",
    "SHARE_WRITE_LIMIT",
    "SHARE_LOOKUP_MISS_LIMIT",
    "resolve_ref",
    "record_key",
    "filter_shared_capabilities",
    "decorate_shared",
    "load_record",
    "list_shared_devices",
    "owner_has_device",
    "task_actor_key",
    "record_shared_dispatch",
    "dispatch_may_emit_events",
    "load_task_actor",
    "route_event",
    "shared_actors",
    "actor_conversation_ids",
    "actor_task_ids",
    "forget_actor_conversations",
    "new_kconv_check",
    "verify_kconv",
    "kconv_digest",
]

"""同一 run 内自动注入的记忆段定格（仅 worker 内存，不落任何存储）。

run 的首次 system 建造（首个模型请求之前）读一次最终记忆段（去重、按窗口裁剪之后，
空串也算），之后本 run 所有 step / 重试 / steer 逐字复用；新 run（含 regenerate /
continue）重新读最新版。显式 memory_recall、记忆写入与压缩不经这里。

授权不定格：每次复用前重算 :class:`MemoryAccess`（绑定 agent、绑定版本、record 是否还在 /
是否被删后重建、是否加密、当前 K_agent 指纹），与定格时不一致即视为授权变化 —— 不复用旧文本，
按当前身份、绑定与权限现读一次并重新定格到本轮结束（撤权 / 缺钥时现读本就只给空串或降级文案）。

挂起续起会换 runner：挂起时把定格按 (owner, conversation, run) 暂存在本进程表里，
续起用会话自己挂起标记里的 run_id 取走（一次性）。表有 TTL 与条数上限，不会无界
驻留；换进程 / 重启后表为空，不阻断续跑，改为按当前有权访问的最新记忆现读一次并固定到本轮结束。
"""
from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional, Tuple

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike


@dataclass(frozen=True)
class MemoryAccess:
    """注入记忆的授权前提。key_digest 只在本进程内存里，用于识别 K_agent 是否变化。"""

    agent_id: str
    present: bool
    record_created_at: str
    encrypted: bool
    key_digest: str
    binding_revision: str = ""


@dataclass(frozen=True)
class FrozenMemory:
    access: MemoryAccess
    text: str


def current_access(
    r: "Optional[SyncRedisLike]",
    user_id: str,
    agent_id: str,
    *,
    binding_revision: str = "",
) -> MemoryAccess:
    from agent.identity_system.storage import agent_record_access_facts

    aid = (agent_id or "").strip()
    brev = str(binding_revision or "").strip()
    facts = agent_record_access_facts(r, user_id, aid) if aid else None
    if facts is None:
        return MemoryAccess(aid, False, "", False, "", brev)
    encrypted, created_at = facts
    digest = ""
    if encrypted:
        from agent.crypto_system.crypto_context import get_active_kagent

        k = get_active_kagent()
        digest = hashlib.sha256(k).hexdigest() if k is not None else ""
    return MemoryAccess(aid, True, created_at, encrypted, digest, brev)


_Key = Tuple[str, str, str]
_PARK_MAX = 256
_parked: "OrderedDict[_Key, Tuple[float, FrozenMemory]]" = OrderedDict()


def _park_ttl_seconds() -> int:
    from agent.tools.tool_defs import SUSPENDED_USER_INPUT_TTL_SECONDS

    return max(1, int(SUSPENDED_USER_INPUT_TTL_SECONDS))


def _expire(now: float) -> None:
    for k in [k for k, (exp, _) in _parked.items() if exp <= now]:
        _parked.pop(k, None)


def park(user_id: str, conversation_id: str, run_id: str, frozen: Optional[FrozenMemory]) -> None:
    """挂起时暂存本 run 的定格，供同进程续起取走。"""
    if frozen is None or not (user_id and conversation_id and run_id):
        return
    now = time.time()
    _expire(now)
    key = (user_id, conversation_id, run_id)
    _parked.pop(key, None)
    _parked[key] = (now + _park_ttl_seconds(), frozen)
    while len(_parked) > _PARK_MAX:
        _parked.popitem(last=False)


def take(user_id: str, conversation_id: str, run_id: str) -> Optional[FrozenMemory]:
    """取走（一次性）。键含 owner / conversation / run，任一不符即取不到。"""
    _expire(time.time())
    hit = _parked.pop((user_id, conversation_id, run_id), None)
    return hit[1] if hit is not None else None


def drop_stale(user_id: str, conversation_id: str, keep_run_id: str) -> None:
    """同会话里已不被挂起标记引用的暂存（挂起已放弃 / 已被新 run 取代）一律清掉。"""
    for k in [k for k in _parked if k[0] == user_id and k[1] == conversation_id and k[2] != keep_run_id]:
        _parked.pop(k, None)


MISSING_SNAPSHOT_MESSAGE = (
    "本次续跑找不到中断前定格的记忆内容（服务已重启、切换了进程，或挂起太久），"
    "为保证同一轮回复里的记忆一致，没有改用最新记忆继续。请重新发送或点继续，开始新的一轮回复。"
)

ACCESS_CHANGED_MESSAGE = (
    "本轮回复开始后，记忆的访问授权或绑定的 agent 发生了变化，"
    "为保证同一轮回复里的记忆一致，没有继续。请重新发送或点继续，开始新的一轮回复。"
)

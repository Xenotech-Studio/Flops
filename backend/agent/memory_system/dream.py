# -*- coding: utf-8 -*-
"""Dream（记忆整理）：每日 3AM / 手动触发的整理 pass。

与 per-turn steward 的关系：**共用工具层 + 存储，换 prompt + 换 harness**。
- 共用：_resolve_memory_path / _apply_exact_replace / get_agentf_text / set_agentf_text /
  容量回压语义（写满即拒，不静默截断）。
- 不同：单阶段、day(今日)/recent/long 三层同时放开读写（steward 是按 phase 裁的）；
  system prompt 是「编辑/园丁·全局视图」而非四步写手；跑前先**惰性备份**、GC 压 long、
  跨层去重、清今日 day 截断疤；**不碰 SOUL**。

加密前提：加密 agent 必须 get_active_kagent() 非空（K_agent 已由现场 wire 或设备协助放进
contextvar），否则直接拒——与 steward._refuse_if_encrypted_no_kagent 同一道纵深防御。

备份：每次「即将做第一处实际修改」时惰性拍一份 agent record 密文快照到
`agent:{uid}:{aid}:dreamsnap:{ts}`，**全部保留、不轮替**（见 docs/devdoc/MEMORY_DREAM.md §6.1）。
拷密文不需 K_agent。

关闭：环境变量 FLOPS_MEMORY_DREAM=0（或 false/off/no）。
每轮最大工具轮数：FLOPS_DREAM_MAX_TURNS（默认 16）。
文件日志：logs/llm_logs/<user_id>/<dream_run_id>_dream.log（关闭：FLOPS_MEMORY_DREAM_LOG=0）。
"""
from __future__ import annotations

import json
import logging
import os
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Set, cast

import litellm

if TYPE_CHECKING:
    from litellm import Choices, ModelResponse

# 以下私有符号是 memory_system/agentf_system 内部共用的机械助手，非模块公开 API 但跨文件复用
from agent.identity_system.storage import (
    _agent_record_key,  # pyright: ignore[reportPrivateUsage]
    get_agentf_text,
    set_agentf_text,
)
from agent.memory_system.steward import (
    _apply_exact_replace,  # pyright: ignore[reportPrivateUsage]
    _resolve_memory_path,  # pyright: ignore[reportPrivateUsage]
    _sanitize_log_path,  # pyright: ignore[reportPrivateUsage]
    memstew_log_file_path,  # 仅复用其父目录约定（logs/llm_logs/<uid>/）
)
from agent.memory_system.tool_guard import encryption_block_reason
# llm_system 尚未纳入类型门槛（返回裸 dict），下方调用点已 cast 到具体类型
from agent.llm_system.responses_backend import FLOPS_BACKEND_KWARG
from agent.llm_system.auxiliary_model import (
    auxiliary_completion,  # pyright: ignore[reportUnknownVariableType]
    temperature_kwargs,  # pyright: ignore[reportUnknownVariableType]
    get_litellm_model_and_kwargs,  # pyright: ignore[reportUnknownVariableType]
    uses_custom_backend_for_auxiliary,
)
from agent.llm_system.proxy_config import llm_proxy_env_for_model
from agent.llm_system.dashscope_cache import maybe_apply_dashscope_context_cache
from agent.usage_system.metering import parse_usage_from_chunk_or_response

logger = logging.getLogger(__name__)

_DREAM_TARGET_ENUM = ["day", "recent", "long"]

# agent record 里需要备份/回滚的记忆密文字段（soul 一并备份，但 dream 不改 SOUL）
_DREAM_SNAPSHOT_CIPHERTEXT_FIELDS = [
    "soul_ciphertext",
    "memory_ciphertext",
    "memory_recent_ciphertext",
    "memory_days_ciphertext",
    "conversation_impressions_ciphertext",
]


# ---------------------------------------------------------------- 开关 / 日志

def dream_enabled() -> bool:
    v = (os.getenv("FLOPS_MEMORY_DREAM") or "1").strip().lower()
    return v not in ("0", "false", "off", "no")


def _dream_log_enabled() -> bool:
    return (os.getenv("FLOPS_MEMORY_DREAM_LOG") or "1").strip().lower() not in (
        "0",
        "false",
        "off",
        "no",
    )


def _dream_max_turns() -> int:
    try:
        n = int((os.getenv("FLOPS_DREAM_MAX_TURNS") or "16").strip())
    except ValueError:
        n = 16
    return max(1, min(n, 48))


def _dream_long_target_pct() -> int:
    try:
        p = int((os.getenv("FLOPS_DREAM_LONG_TARGET_PCT") or "80").strip())
    except ValueError:
        p = 80
    return max(30, min(p, 100))


def dream_log_file_path(user_id: str, dream_run_id: str) -> Path:
    base = memstew_log_file_path(user_id, "x").parent  # logs/llm_logs/<uid>/
    rid = _sanitize_log_path(dream_run_id or "unknown")
    return base / f"{rid}_dream.log"


def _open_dream_log(user_id: str, dream_run_id: str) -> Optional[Any]:
    if not _dream_log_enabled():
        return None
    try:
        path = dream_log_file_path(user_id, dream_run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        return open(path, "a", encoding="utf-8")
    except Exception:
        return None


def _log_line(log_file: Optional[Any], msg: str) -> None:
    if not log_file:
        return
    try:
        log_file.write(msg.rstrip() + "\n")
        log_file.flush()
    except Exception:
        pass


# ---------------------------------------------------------------- 备份 / 回滚

def _load_raw_agent_record(r: Any, uid: str, aid: str) -> Optional[Dict[str, Any]]:
    """读原始 agent record（**不解密**）。备份/回滚只搬密文，无需 K_agent。"""
    key = _agent_record_key(uid, aid)
    try:
        raw = r.get(key)
    except Exception:
        return None
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        d = json.loads(raw)
        return cast(Dict[str, Any], d) if isinstance(d, dict) else None
    except Exception:
        return None


def _dream_snapshot_key(uid: str, aid: str, ts: str) -> str:
    return f"{_agent_record_key(uid, aid)}:dreamsnap:{ts}"


def snapshot_agent_memory(r: Any, uid: str, aid: str, ts: str) -> Optional[str]:
    """惰性备份：把当前 record 的记忆密文字段拷进 dreamsnap:{ts}。返回快照 key 或 None。

    只搬密文（+ encrypted/k_agent_blob 便于自洽回滚），不解密、不需 K_agent。
    全部保留、不轮替（FLOPS_DREAM_SNAPSHOT_KEEP=0 语义）。
    """
    rec = _load_raw_agent_record(r, uid, aid)
    if not rec:
        return None
    snap: Dict[str, Any] = {
        "_dreamsnap_ts": ts,
        "encrypted": rec.get("encrypted"),
        "k_agent_blob": rec.get("k_agent_blob"),
    }
    for f in _DREAM_SNAPSHOT_CIPHERTEXT_FIELDS:
        if f in rec:
            snap[f] = rec[f]
    try:
        r.set(_dream_snapshot_key(uid, aid, ts), json.dumps(snap, ensure_ascii=False))
        return _dream_snapshot_key(uid, aid, ts)
    except Exception:
        logger.warning("dream: snapshot 写入失败 uid=%s aid=%s ts=%s", uid, aid, ts, exc_info=False)
        return None


def list_dream_snapshots(r: Any, uid: str, aid: str) -> List[str]:
    """列出该 agent 的所有 dream 快照时间戳（新→旧）。"""
    prefix = _dream_snapshot_key(uid, aid, "")
    out: List[str] = []
    try:
        for k in r.scan_iter(match=prefix + "*"):
            ks = k.decode("utf-8") if isinstance(k, bytes) else str(k)
            out.append(ks[len(prefix):])
    except Exception:
        return []
    return sorted(out, reverse=True)


def dream_snapshot_meta(r: Any, uid: str, aid: str, ts: str) -> Optional[Dict[str, Any]]:
    """读某份快照的元信息（各密文字段字符长度），不解密。快照不存在返回 None。"""
    try:
        raw = r.get(_dream_snapshot_key(uid, aid, ts))
    except Exception:
        return None
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        snap = json.loads(raw)
    except Exception:
        return None
    out: Dict[str, Any] = {"ts": ts, "encrypted": snap.get("encrypted")}
    for f in _DREAM_SNAPSHOT_CIPHERTEXT_FIELDS:
        if isinstance(snap.get(f), str):
            out[f + "_len"] = len(snap[f])
    return out


def restore_dream_snapshot(
    r: Any,
    uid: str,
    aid: str,
    ts: str,
    *,
    expected_updated_at: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """把某份快照的记忆密文字段经原子 WATCH/MULTI/EXEC 写回 agent record（**回滚**）。

    直接搬密文、**不需 K_agent、不经 _save_agent_record 的重加密**——快照里就是已加密态，
    原样写回即可。只覆盖 _DREAM_SNAPSHOT_CIPHERTEXT_FIELDS 中快照实际含有的字段；
    不动 encrypted / k_agent_blob / 其它元数据（仅刷新 updated_at）。

    安全边界：
    - 默认走**条件回滚**：必须提供当前 live record 的 ``expected_updated_at``，缺失或过期一律拒绝，
      防止把快照之后的新写入无条件回滚覆盖；
    - 仅当管理员确需紧急无条件覆盖时才允许显式传 ``force=True``；
    - 无论是否 ``force``，一律强制 ``require_atomic=True``（WATCH/MULTI/EXEC 原子写，不静默退化）。

    返回 {ok, restored: [字段名], note}。
    """
    from agent.identity_system.storage import (
        AgentRecordConflictError,
        _update_agent_record_atomic,  # pyright: ignore[reportPrivateUsage]
    )

    want_updated_at: Optional[str] = (
        expected_updated_at.strip()
        if isinstance(expected_updated_at, str) and expected_updated_at.strip()
        else None
    )
    if not force and want_updated_at is None:
        return {
            "ok": False,
            "note": "条件回滚必须提供 expected_updated_at（避免覆盖快照后的新写入；若确需无条件回滚请显式传 force=True）",
        }

    snap_key = _dream_snapshot_key(uid, aid, ts)
    try:
        raw_snap = r.get(snap_key)
    except Exception as e:
        return {"ok": False, "note": f"读快照失败: {e}"}
    if not raw_snap:
        return {"ok": False, "note": f"快照不存在: {snap_key}"}
    if isinstance(raw_snap, bytes):
        raw_snap = raw_snap.decode("utf-8", "replace")
    try:
        snap = json.loads(raw_snap)
    except Exception as e:
        return {"ok": False, "note": f"快照解析失败: {e}"}

    fields_to_restore: Dict[str, str] = {
        f: snap[f]
        for f in _DREAM_SNAPSHOT_CIPHERTEXT_FIELDS
        if isinstance(snap.get(f), str)
    }
    if not fields_to_restore:
        return {"ok": False, "note": "快照里没有可回滚的记忆密文字段"}

    def _mutate_restore(raw_rec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not raw_rec:
            raise KeyError("agent record 不存在")
        rec = dict(raw_rec)
        for f, ct in fields_to_restore.items():
            rec[f] = ct
        return rec

    try:
        _update_agent_record_atomic(
            r,
            uid,
            aid,
            _mutate_restore,
            expected_updated_at=want_updated_at,
            require_atomic=True,
        )
    except KeyError:
        return {"ok": False, "note": "agent record 不存在"}
    except AgentRecordConflictError as e:
        return {"ok": False, "note": f"回滚并发冲突（已取消，未覆盖新写入）: {e}"}
    except Exception as e:
        return {"ok": False, "note": f"写回 record 失败: {e}"}
    restored = list(fields_to_restore.keys())
    return {"ok": True, "restored": restored, "note": f"已从 {ts} 回滚 {len(restored)} 个字段"}


# ---------------------------------------------------------------- 工具定义

DREAM_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "memory_read_file",
            "description": (
                "读取某层记忆全文（UTF-8）。target=day(今日)/recent(MEMORY_RECENT)/long(MEMORY.md)。"
                "结果附 used_chars/max_chars/remaining_chars，据此判断是否需要压缩。"
                "改某层前必须先 read 该层，使 old_string 与磁盘一致。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "enum": _DREAM_TARGET_ENUM},
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_apply_edit",
            "description": (
                "对某层记忆做精确局部替换：全文找与 old_string 完全一致且唯一的片段替换为 new_string"
                "（空 new_string=删除该段）。保留字：old_string=END 末尾追加；ALL 全文替换（先 read）；"
                "空文件首次写入用 old_string=空串。**写满即拒不截断**：超上限会返回错误并告知用量，"
                "须先删旧/合并腾空间再写。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "enum": _DREAM_TARGET_ENUM},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                },
                "required": ["target", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dream_done",
            "description": "整理完成（或确认无需改动）时调用一次，结束本次 dream。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


# ---------------------------------------------------------------- prompt

def _dream_system_prompt(long_target_pct: int) -> str:
    return f"""你是 Flops 的「Dream」——每日睡眠时运行的记忆园丁/编辑。与对话中「写手」steward 不同：
你**拥有全局视图**（今日 day、近期 recent、长期 long 三层可同时读写），职责是**整理**而非追加：
压缩、去重、纠错，让分层记忆保持「少而准」。

【你要做的】
1. long（MEMORY.md）：合并同类项；删除已失效的一次性细节（commit 短哈希、毫秒级耗时、临时调试状态）；
   对照 recent/day 去重。目标：把 long 压回 **≤{long_target_pct}% 上限**，给日常 steward 腾出写入空间。
   主干（稳定偏好/长期约定/经验）保守对待，别为润色重写；但可放心删噪声、并同类项。
2. recent（MEMORY_RECENT）：裁掉相对近况已过时/被替代的叙事；与 long 重复的改成一句指向性归纳。
3. day（今日）：若发现 `…（系统截断）` 残句，清掉那半句碎片；把当日概括收敛成连贯一段。
4. 跨层去重：一条事实只留在最合适的一层，其余留指针。

【硬约束】
· **绝不修改 SOUL**（本轮没有 SOUL 工具）。
· 只删「确定过时/重复/噪声」的内容；不确定就留着。绝不编造事实。
· 保持语义连续：保留旧记忆的长期目标、稳定偏好、未完成事项等主锚点。
· 改某层前先 memory_read_file 该层核对全文；写满被拒时先删旧/合并再写，**不要**靠追加堆满。
· 首选输出是工具调用，不要长篇解释；整理完（或确认无需改）调用 dream_done 一次。"""


def _dream_user_message(today_iso: str, used_summary: str) -> str:
    return f"""【本次 dream】今日日期（day 键）：{today_iso}

下面是三层记忆的当前用量概览（详情请用 memory_read_file 逐层读全文再改）：
{used_summary}

请按 system 指引整理：先 read long 全文评估，压缩去重到目标水位；再 recent；再今日 day（清截断残句）。
无处可改的层跳过即可。完成后调用 dream_done。"""


# ---------------------------------------------------------------- 工具执行

def _dream_used_line(r: Any, uid: str, aid: str, today_iso: str) -> str:
    lines: List[str] = []
    for tgt in _DREAM_TARGET_ENUM:
        path, max_c, _ = _resolve_memory_path(aid, today_iso, tgt)
        used = len(get_agentf_text(r, uid, path or "") or "")
        pct = int(used * 100 / max_c) if max_c else 0
        lines.append(f"- {tgt}: {used}/{max_c} 字符（{pct}%）")
    return "\n".join(lines)


def _execute_dream_tool(
    name: str,
    args: Dict[str, Any],
    r: Any,
    uid: str,
    aid: str,
    today_iso: str,
    dream_run_id: str,
    applied: Set[str],
    backup_state: Dict[str, Any],
    log_f: Optional[Any],
) -> str:
    if name == "dream_done":
        return json.dumps({"ok": True, "message": "已结束"}, ensure_ascii=False)

    tgt = (args.get("target") or "").strip().lower()
    if tgt not in _DREAM_TARGET_ENUM:
        return json.dumps({"ok": False, "error": f"未知 target: {tgt!r}"}, ensure_ascii=False)
    path, max_c, label = _resolve_memory_path(aid, today_iso, tgt)
    if not path:
        return json.dumps({"ok": False, "error": "未知 target"}, ensure_ascii=False)

    if name == "memory_read_file":
        text = (get_agentf_text(r, uid, path) or "").replace("\r\n", "\n").replace("\r", "\n")
        return json.dumps(
            {
                "ok": True,
                "target": tgt,
                "content": text,
                "used_chars": len(text),
                "max_chars": max_c,
                "remaining_chars": max(0, max_c - len(text)),
            },
            ensure_ascii=False,
        )

    if name == "memory_apply_edit":
        old_string = args.get("old_string")
        new_string = args.get("new_string")
        if not isinstance(old_string, str):
            old_string = "" if old_string is None else str(old_string)
        if not isinstance(new_string, str):
            new_string = "" if new_string is None else str(new_string)
        current = (get_agentf_text(r, uid, path) or "").replace("\r\n", "\n").replace("\r", "\n")
        new_full, err = _apply_exact_replace(current, old_string, new_string)
        if err:
            return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
        assert new_full is not None
        # 容量回压：与 steward 同语义，写满即拒不截断
        if len(new_full) > max_c:
            return json.dumps(
                {
                    "ok": False,
                    "error": (
                        f"写入被拒：本层（{label}）上限 {max_c}，当前已用 {len(current)}，"
                        f"本次写入后将达 {len(new_full)}（超出 {len(new_full) - max_c}）。"
                        "dream 的职责就是压缩：请先删旧/合并同类项腾空间再写。"
                    ),
                    "used_chars": len(current),
                    "max_chars": max_c,
                },
                ensure_ascii=False,
            )
        # 惰性备份：本次 dream 第一处实际写入前拍一份快照
        if not backup_state.get("done"):
            snap_key = snapshot_agent_memory(r, uid, aid, backup_state["ts"])
            backup_state["done"] = True
            backup_state["key"] = snap_key
            _log_line(log_f, f"lazy-backup -> {snap_key}")
        try:
            set_agentf_text(r, uid, path, new_full, expected_text=current)
            applied.add(label)
            return json.dumps(
                {
                    "ok": True,
                    "target": tgt,
                    "message": "已写入",
                    "used_chars": len(new_full),
                    "max_chars": max_c,
                    "remaining_chars": max(0, max_c - len(new_full)),
                },
                ensure_ascii=False,
            )
        except Exception as e:
            return json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)

    return json.dumps({"ok": False, "error": f"未知工具: {name}"}, ensure_ascii=False)


# ---------------------------------------------------------------- litellm 适配（同 steward）

def _tool_call_to_dict(tc: Any) -> Dict[str, Any]:
    fn = getattr(tc, "function", None)
    name = getattr(fn, "name", None) or ""
    raw_args = getattr(fn, "arguments", None) if fn is not None else None
    if isinstance(raw_args, dict):
        args_str = json.dumps(raw_args, ensure_ascii=False)
    elif isinstance(raw_args, str):
        args_str = raw_args
    else:
        args_str = "{}"
    return {
        "id": getattr(tc, "id", "") or "",
        "type": getattr(tc, "type", None) or "function",
        "function": {"name": name, "arguments": args_str},
    }


def _assistant_message_to_dict(message: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "role": getattr(message, "role", None) or "assistant",
        "content": getattr(message, "content", None),
    }
    tcs = getattr(message, "tool_calls", None)
    if tcs:
        out["tool_calls"] = [_tool_call_to_dict(tc) for tc in tcs]
    return out


def _parse_tool_arguments(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return cast(Dict[str, Any], raw)
    if isinstance(raw, str):
        try:
            o = json.loads(raw)
            return cast(Dict[str, Any], o) if isinstance(o, dict) else {}
        except Exception:
            return {}
    return {}


# ---------------------------------------------------------------- 入口

def run_dream_sync(
    r: Any,
    user_id: str,
    agent_id: str,
    dream_run_id: str,
    main_model_id: str,
    today_iso: str,
    *,
    now_ts: str = "",
) -> Dict[str, Any]:
    """同步跑一次 dream。要求：加密 agent 时 K_agent 已在 contextvar。

    返回 {ok, applied, snapshot, usage, note}。
    """
    if not dream_enabled():
        return {"ok": False, "note": "dream disabled"}
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not r or not uid or not aid:
        return {"ok": False, "note": "missing r/uid/aid"}

    # 加密守卫：与 steward 共用同一判定（fail-closed，理由见 tool_guard）。
    # dream 比 per-turn steward 更需要它 —— 它做 GC、跨层去重、整层重写。
    def _load(*a: Any, **kw: Any) -> Optional[Dict[str, Any]]:
        from agent.identity_system.storage import _load_agent_record  # noqa: PLC0415  # pyright: ignore[reportPrivateUsage]
        return _load_agent_record(*a, **kw)

    def _kagent() -> Optional[bytes]:
        from agent.crypto_system.crypto_context import get_active_kagent  # noqa: PLC0415
        return get_active_kagent()

    _block = encryption_block_reason(r, uid, aid, load_agent_record=_load, active_kagent=_kagent)
    if _block is not None:
        return {"ok": False, "note": _block}

    logical_model = (main_model_id or "").strip()
    if not logical_model:
        return {"ok": False, "note": "空 model id"}

    ts = (now_ts or "").strip() or (dream_run_id or "unknown")
    backup_state: Dict[str, Any] = {"ts": ts, "done": False, "key": None}
    applied: Set[str] = set()
    usage_acc: Optional[Dict[str, int]] = None
    max_turns = _dream_max_turns()
    log_f = _open_dream_log(uid, dream_run_id)

    try:
        _log_line(
            log_f,
            f"{datetime.now(timezone.utc).isoformat()} === dream start run_id={dream_run_id} "
            f"model={logical_model} agent={aid} today={today_iso} max_turns={max_turns}",
        )
        used_summary = _dream_used_line(r, uid, aid, today_iso)
        _log_line(log_f, f"used:\n{used_summary}")

        _lm_model, _lm_kw = get_litellm_model_and_kwargs(logical_model)
        _lm_kw.pop(FLOPS_BACKEND_KWARG, None)  # 本入口直接调用 Chat Completions
        msg_list: List[Dict[str, Any]] = [
            {"role": "system", "content": _dream_system_prompt(_dream_long_target_pct())},
            {"role": "user", "content": _dream_user_message(today_iso, used_summary)},
        ]

        saw_done = False
        for turn_i in range(max_turns):
            _log_line(log_f, f"--- turn {turn_i + 1}/{max_turns}")
            _msgs = maybe_apply_dashscope_context_cache(
                cast(List[Mapping[str, Any]], msg_list), logical_model
            )
            if uses_custom_backend_for_auxiliary(logical_model):
                response = cast(
                    "ModelResponse",
                    auxiliary_completion(
                        logical_model,
                        messages=_msgs,
                        tools=DREAM_TOOLS,
                        tool_choice="auto",
                        **temperature_kwargs(_lm_model, 0),
                    ),
                )
            else:
                with llm_proxy_env_for_model(logical_model):
                    response = cast(
                        "ModelResponse",
                        litellm.completion(  # pyright: ignore[reportUnknownMemberType]
                            model=_lm_model,
                            messages=_msgs,
                            tools=DREAM_TOOLS,
                            tool_choice="auto",
                            **temperature_kwargs(_lm_model, 0),
                            **_lm_kw,
                        ),
                    )
            step_u = parse_usage_from_chunk_or_response(response)
            if step_u:
                if usage_acc is None:
                    usage_acc = dict(step_u)
                else:
                    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                        usage_acc[k] = int(usage_acc.get(k, 0)) + int(step_u.get(k, 0))

            if not getattr(response, "choices", None):
                _log_line(log_f, "(no choices; stop)")
                break
            # 未传 stream=True，choices[0] 运行时恒为 Choices（非 StreamingChoices）；
            # ModelResponse.choices 的类型标注是 List[Union[Choices, StreamingChoices]]
            message = cast("Choices", response.choices[0]).message
            tool_calls = getattr(message, "tool_calls", None)
            if not tool_calls:
                # 没有工具调用：给一次收尾提示，仍不动就停
                _log_line(log_f, "(no tool_calls; stop)")
                break
            msg_list.append(_assistant_message_to_dict(message))
            for tc in tool_calls:
                fn = getattr(tc, "function", None)
                fn_name = getattr(fn, "name", None) or ""
                args = _parse_tool_arguments(getattr(fn, "arguments", None) if fn else None)
                tid = getattr(tc, "id", None) or ""
                result = _execute_dream_tool(
                    fn_name, args, r, uid, aid, today_iso, dream_run_id, applied, backup_state, log_f
                )
                _log_line(log_f, f"tool {fn_name} args={json.dumps(args, ensure_ascii=False)[:400]} -> {result[:400]}")
                msg_list.append({"role": "tool", "tool_call_id": tid, "content": result})
                if fn_name == "dream_done":
                    saw_done = True
            if saw_done:
                break

        _log_line(
            log_f,
            f"=== dream end run_id={dream_run_id} applied={sorted(applied)} "
            f"snapshot={backup_state.get('key')} usage={usage_acc} done={saw_done}",
        )
        return {
            "ok": True,
            "applied": sorted(applied),
            "snapshot": backup_state.get("key"),
            "usage": usage_acc,
            "note": "done" if saw_done else "ended_without_done",
        }
    except Exception as e:
        _log_line(log_f, f"EXCEPTION run_id={dream_run_id}: {e}\n{traceback.format_exc()}")
        logger.warning("dream 调用失败 run_id=%s: %s", dream_run_id, e, exc_info=False)
        return {"ok": False, "note": f"exception: {e}", "applied": sorted(applied)}
    finally:
        if log_f:
            try:
                log_f.close()
            except Exception:
                pass


__all__ = [
    "DREAM_TOOLS",
    "dream_enabled",
    "dream_log_file_path",
    "dream_snapshot_meta",
    "list_dream_snapshots",
    "restore_dream_snapshot",
    "run_dream_sync",
    "snapshot_agent_memory",
]

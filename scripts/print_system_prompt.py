#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
临时测试脚本：打印「用户问了某问题」时 AI 看到的完整请求：system、用户消息、以及发给 LLM 的工具列表。

用法（在项目根目录 Flops 下）：
  python scripts/print_system_prompt.py
  python scripts/print_system_prompt.py --user steven
  python scripts/print_system_prompt.py --user steven --agent default
  python scripts/print_system_prompt.py --user steven --conversation <conversation_id>
  python scripts/print_system_prompt.py --user steven --conversation latest
  python scripts/print_system_prompt.py --user steven --list-agents
  # 加密用户：贴 web 端"复制对话诊断信息"导出的 blob，自动解出真实 SOUL/记忆并复现 blob 里那条对话
  python scripts/print_system_prompt.py --diag-blob 'flops-diag:v1:...'

输出行为：
- **默认**自动写入 `logs/system_prompt_tests/<scenario>.md`，文件名按 (user, agent, conv) 三维度生成：
  `mock__no-conv.md` / `steven__conv-90a9a404.md` / `steven__agent-default__conv-latest.md` 等。
  不需要手动 `> /tmp/xxx.txt`，跑完末尾会在 stderr 打印实际写入路径。
- `--stdout` 跳过文件写入、照旧打到 stdout（用于管道）。
- `--list-agents` 也不写文件（短列表查询，留在 stdout 直观）。

说明：
- **默认为 mock（不连 Redis）**：不传 --user（且未设环境变量 FLOPS_PRINT_SYSTEM_USER）时 user_id="" → 不连 Redis，
  落盘 `mock__no-conv.md`。SOUL 段使用与新建用户相同的种子正文（`DEFAULT_SOUL_SEED_FOR_NEW_USER`），便于本地看结构；
  在线执行端、执行端记忆等为纯 mock（与线上一致需 `--user <真实用户>` 连 Redis）。显式 `--user ""` 等价于默认 mock。
- 想默认指向某真实用户，设环境变量 FLOPS_PRINT_SYSTEM_USER（在未传 --user 时生效）；或每次显式 `--user steven`。
- 连接 Redis 后会在解析前调用 ensure_user_has_at_least_one_agentf_soul：用户没有任何 agent 记录时，
  会 reconcile 旧 agentf: 键或写入 default agent（JSON + user_agents SET，与线上一致）。
- **在线执行端**：只要连接了用户 Redis，会把 `server.redis_client_user` 指向同一连接，并调用
  `server._list_online_local_executors`、`server._load_executor_memory`、`server._session_default_device_id_for_prompt`、
  `server.build_available_tools_for_chat`（含 `skill_overlay_packages`），与流式 chat 循环对齐。
- **默认不指定 `--conversation` = 模拟一条「刚开局」的对话**：用户只有那一句示例问句；会话级字段为空（无 skill 索引、无 overlay、无已选默认执行端），
  已打开工具包仅由下方 `MOCK_OPENED_PACKAGES` 决定（默认含 `/tools/flowdoc` 与 `/tools/web_search`）。在线执行端列表仍从 Redis 读真值（与「新对话第一步」时服务器能看到哪些机器在线一致）。
- **`--conversation`（可选）**：仅当你要对照**某条已存在的真实会话**（已打开包、技能索引、invoke 后的 overlay、绑定 agent 等）与线上一致时再传；
  用 `load_merged_conversation` 读 Redis，不写回。不是模拟新对话所必需。
- **`--conversation latest`**：不手写 UUID，自动选该用户在 Redis 里**最近更新**的一条会话（与 `GET /api/conversations` 列表排序规则一致：`conversations:{user_id}` 集合 + 根键 `updated_at` 倒序）。
- 未指定 `--agent` 且无 `--conversation` 时：在 ensure 之后取 list_agentf_soul_agent_ids 的**第一个**（与线上一致：用户可保存自定义顺序，否则为字母序）。

- **加密 agent / 会话**：真实用户的 agent record 多为 encrypted=True（soul 等以 *_ciphertext 落地），
  离线脚本默认不持有 K_agent → 读出空 SOUL。不提供密钥时 SOUL 段填占位文案、系统提示其余部分照常构建
  （stderr 给警告）；要看真实 SOUL / 记忆 / 会话历史，传 `--diag-blob 'flops-diag:v1:...'`——web 端
  "复制对话诊断信息"导出的 blob，自带 user_id / bound_agent_id / conv_id 与 K_agent / K_conv，贴一个即可
  复现那条对话的完整请求（--user / --agent / --conversation 显式给定时优先）。裸 K_conv / K_agent 用户拿不到，
  故不提供单独 key 参数。形态同 scripts/dev_decrypt_diag.py。

修改下方 MOCK_OPENED_PACKAGES 可改变「无 --conversation」时的模拟已打开工具包。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from typing import Any, Dict, List, Optional

# 脚本现在位于 Flops/scripts/print_system_prompt.py。
# 需要把 Flops/（server.py 等顶层模块）和 Flops/backend/（agentf_system / conversation_system 等）
# 都加到 sys.path，跟生产环境 uvicorn 起在 Flops/ 时的 import 形态对齐。
_FLOPS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_FLOPS_ROOT, "backend"))
sys.path.insert(0, _FLOPS_ROOT)

# 无 --conversation 时模拟已打开的工具包（改这里即可换一组包做测试）
MOCK_OPENED_PACKAGES = [
    # "/tools/general",
    "/tools/flowdoc",  # FlowDoc：编辑前须再 doc_read（历史 read 可能过时）、doc_write/edit/patch_as_md 等
    # "/tools/web_search",  # Web search：search_engine、fetch_url_rendered、fetch_url
    "/tools/skills",  # Skills：install_skill_on_executor、invoke_skill_on_executor、list_workspace_skills_on_executor
]

import redis

from agent.identity_system.storage import (
    ensure_agent_soul_file_exists,
    ensure_user_has_at_least_one_agentf_soul,
    get_agent_profile,
    get_agent_memory_system_section_text,
    get_agentf_text,
    is_valid_bound_agent_id,
    list_agentf_soul_agent_ids,
)
from agent.llm_system.prompts import (
    DEFAULT_SOUL_SEED_FOR_NEW_USER,
    build_chat_system_prompt_content,
    build_platform_system_body_for_memory_dedupe,
    build_runtime_context_dict,
)
from agent.conversation_system.compress import build_llm_messages_with_context_projection
from agent.conversation_system.store import conversation_meta_key, load_merged_conversation
from agent.tool_system.navigation import set_redis_client
from agent.tool_system.registry import (
    get_available_domains,
    get_tool_catalog_json,
    get_opened_package_prompts,
)
from subsystems.user_system.user_apis import REDIS_HOST, REDIS_PORT, REDIS_USER_DB

# 与 server.py 的 _LLM_RUNTIME_GLOSSARY / _LLM_EXECUTOR_SELECTION_POLICY 保持同步（dev script，避免 import server.py 触发 FastAPI 启动副作用）
_CHAT_RUNTIME_GLOSSARY = {
    "executor": "本地执行端/执行器（桌面端或 headless runtime 注册到服务器的设备）",
    "executer": "同 executor（用户可能拼写为 executer）",
    "device_id": "执行端的稳定唯一 ID。用户改设备名（device_name）后它仍然不变；工具参数、跨轮记忆、内部引用一律用它。",
    "device_name": "执行端的人类可读备注，用户可在 Web 设置 → 可用设备页面随时改，不稳定；仅在面向用户的措辞里用更友好，跨轮引用与工具参数请始终用 device_id。",
    "session_default_device_id": "当前对话的默认执行端 device_id（仅当已调用 select_default_executor_for_current_session 设置且该端仍在线时有值）。未设置时简报为未选择；多机在线且未设置时须在工具参数中传 device_id。",
    "executor.cursor.agent": "执行端已安装 Cursor CLI（cursor 在 PATH），可通过 local_cursor_agent 工具在该端运行 Cursor Agent 完成代码级任务。本系统「支持 Cursor」即指有在线执行端具备此能力。",
}
_CHAT_EXECUTOR_SELECTION_POLICY = {
    "require_device_id_when_multiple_online": True,
    "notes": "If more than one executor is online and the session default is not set, local_* / install_skill_on_executor / invoke_skill_on_executor must include device_id or call select_default_executor_for_current_session.",
}


def _example_package_catalog():
    """使用 server 注册后的 get_available_domains()（与 server 一致）。"""
    return get_available_domains()


def _normalize_opened_tool_packages(raw: Any) -> List[str]:
    opened = raw if isinstance(raw, list) else []
    return [
        p.strip()
        for p in opened
        if isinstance(p, str) and p.strip() and p.strip().startswith("/tools/") and p.strip() != "/tools"
    ]


def _example_runtime_dict_no_redis(opened_packages: list):
    """无用户 Redis 时的占位运行时（假执行端）。"""
    tool_catalog = get_tool_catalog_json(include_root=True, include_parameters=False)
    online_executors = [
        {
            "device_id": "dev_demo_001",
            "device_name": "我的 Mac",
            "capabilities": [
                "executor.files.list",
                "executor.files.read",
                "executor.command.exec",
                "executor.cursor.agent",
            ],
            "workspace_root": "/Users/demo/FlowSeries/Flops",
            "workspace_skills": [
                {"skill_slug": "demo_skill", "skill_md_relative": "skills/demo_skill/SKILL.md", "description": "示例"},
            ],
            "updated_at": "2025-02-25T10:00:00",
            "last_heartbeat_at": "2025-02-25T10:05:00",
        },
    ]
    return build_runtime_context_dict(
        opened_tool_packages=opened_packages,
        tool_catalog=tool_catalog,
        online_executors=online_executors,
        session_default_device_id="dev_demo_001",
        executor_memory=None,
        executor_selection_policy=_CHAT_EXECUTOR_SELECTION_POLICY,
        glossary=_CHAT_RUNTIME_GLOSSARY,
    )


def _runtime_dict_like_chat(
    *,
    opened_packages: List[str],
    online_executors_full: List[Dict[str, Any]],
    session_default_device_id: str,
    executor_memory: Optional[Dict[str, Any]],
    skill_catalog: List[Dict[str, Any]],
    skill_tool_package_overlay: List[str],
    active_skill_meta: Dict[str, Any],
    active_skill_prompt: str,
) -> Dict[str, Any]:
    tool_catalog = get_tool_catalog_json(include_root=True, include_parameters=False)
    slim = [
        {
            "device_id": ex.get("device_id"),
            "device_name": ex.get("device_name"),
            "capabilities": ex.get("capabilities", []),
            "workspace_skills": ex.get("workspace_skills") if isinstance(ex.get("workspace_skills"), list) else [],
            "workspace_root": ex.get("workspace_root", ""),
            "updated_at": ex.get("updated_at", ""),
            "last_heartbeat_at": ex.get("last_heartbeat_at", ""),
        }
        for ex in online_executors_full
    ]
    return build_runtime_context_dict(
        opened_tool_packages=opened_packages,
        tool_catalog=tool_catalog,
        online_executors=slim,
        session_default_device_id=session_default_device_id or None,
        executor_memory=executor_memory,
        executor_selection_policy=_CHAT_EXECUTOR_SELECTION_POLICY,
        glossary=_CHAT_RUNTIME_GLOSSARY,
        skill_catalog=skill_catalog,
        skill_tool_package_overlay=skill_tool_package_overlay,
        active_skill_meta=active_skill_meta,
        active_skill_prompt=active_skill_prompt,
    )


def _connect_user_redis():
    return redis.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        db=REDIS_USER_DB,
        decode_responses=False,
        socket_connect_timeout=5,
        socket_timeout=5,
    )


def _latest_conversation_id_for_user(r: redis.Redis, user_id: str) -> Optional[str]:
    """
    与 server.py「GET /api/conversations」一致：conversations:{user_id} 列出 id，读各 conversation 根键 meta，
    按 updated_at 字符串倒序（缺省时回退 created_at），取第一条。
    """
    uid = (user_id or "").strip()
    if not uid:
        return None
    conversations_key = f"conversations:{uid}"
    try:
        raw_ids = r.smembers(conversations_key) or set()
    except Exception:
        return None
    rows: List[tuple[str, str]] = []
    for raw_id in raw_ids:
        cid = raw_id.decode("utf-8") if isinstance(raw_id, (bytes, bytearray)) else str(raw_id)
        cid = cid.strip()
        if not cid:
            continue
        key = f"conversation:{uid}:{cid}"
        if not r.exists(key):
            continue
        try:
            raw_meta = r.get(key)
            s = raw_meta.decode("utf-8") if isinstance(raw_meta, (bytes, bytearray)) else (raw_meta or "")
            conv_data = json.loads(s) if s.strip() else {}
        except Exception:
            continue
        if not isinstance(conv_data, dict):
            continue
        sort_ts = str(conv_data.get("updated_at") or conv_data.get("created_at") or "").strip()
        rows.append((sort_ts, cid))
    if not rows:
        return None
    rows.sort(key=lambda x: x[0], reverse=True)
    return rows[0][1]


def _bound_agent_preview_readonly(r: redis.Redis, user_id: str, conv_data: Dict[str, Any]) -> str:
    """
    与 resolve_conversation_bound_agent_id 的选定规则一致，但不写回会话（避免打印脚本改 Redis）。
    """
    ensure_user_has_at_least_one_agentf_soul(r, user_id)
    ids = list_agentf_soul_agent_ids(r, user_id)
    if not ids:
        return "default"
    bound = str(conv_data.get("bound_agent_id") or "").strip()
    if is_valid_bound_agent_id(bound):
        if bound not in ids:
            ensure_agent_soul_file_exists(r, user_id, bound)
        return bound
    return ids[0]


# ── 加密 agent / 会话支持 ────────────────────────────────────────────────────
# 真实用户的 agent record 多为 encrypted=True：soul/memory 等以 *_ciphertext 落地，
# 只有 K_agent 在 contextvar 里时 _parse_agent_record 才解得出。离线脚本默认不持有
# K_agent → soul 读出来是空，旧逻辑会直接 RuntimeError 退出（就是"输出为空 / 崩"的成因）。
# 这里给两条出路：
#   1) 传 --diag-blob → 装入其中的 K_agent / K_conv，照常解出真实 SOUL / 会话历史；
#   2) 不提供 → 不再崩，SOUL 段填占位文案，系统提示其余部分照常构建。
# blob 由 web 端"复制对话诊断信息"按钮导出，是加密用户唯一可用的密钥来源——裸 K_conv / K_agent
# 用户拿不到，所以脚本不提供单独的 key 参数。形态与 scripts/dev_decrypt_diag.py 对齐。
_DIAG_BLOB_PREFIX = "flops-diag:v1:"

_ENCRYPTED_SOUL_PLACEHOLDER = (
    "（此 agent 为加密 agent，本离线脚本未持有可解出的 K_agent —— SOUL 正文无法显示。\n"
    "若要预览真实 SOUL，请传 --diag-blob 'flops-diag:v1:...'"
    "（web 端\"复制对话诊断信息\"导出）。\n"
    "下方系统提示其余部分照常构建，仅此 SOUL 段为占位。）"
)


def _parse_diag_blob(raw: str) -> Dict[str, Any]:
    s = (raw or "").strip()
    if not s.startswith(_DIAG_BLOB_PREFIX):
        raise SystemExit(f"--diag-blob 缺少前缀 {_DIAG_BLOB_PREFIX!r}")
    try:
        payload = json.loads(base64.b64decode(s[len(_DIAG_BLOB_PREFIX):]).decode("utf-8"))
    except Exception as e:  # noqa: BLE001 — dev 脚本，原样回报解析失败
        raise SystemExit(f"--diag-blob 解析失败：{type(e).__name__}: {e}")
    if not isinstance(payload, dict):
        raise SystemExit("--diag-blob 解出的不是 JSON object")
    return payload


def _decode_key_b64(label: str, value: str) -> bytes:
    try:
        kb = base64.b64decode((value or "").strip())
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"{label} base64 解码失败：{type(e).__name__}: {e}")
    if len(kb) != 32:
        raise SystemExit(f"{label} 长度异常：{len(kb)} 字节（应为 32）")
    return kb


def _install_keys_from_diag(payload: Dict[str, Any]) -> str:
    """把 diag blob 里的 K_agent / K_conv 装入 contextvar，返回一行说明（供 stderr）。

    blob 是加密用户唯一可用的密钥来源。缺某把 key（明文对话 / 明文 agent）正常跳过；
    key base64 / 长度错则 fail-loud。
    """
    notes: List[str] = []
    k_agent_b64 = str(payload.get("k_agent_b64") or "").strip()
    k_conv_b64 = str(payload.get("k_conv_b64") or "").strip()
    if k_agent_b64:
        from flops_agent.crypto.crypto_context import set_active_kagent

        set_active_kagent(_decode_key_b64("K_agent", k_agent_b64))
        notes.append("K_agent 已装入")
    if k_conv_b64:
        from flops_agent.crypto.crypto_context import set_active_kconv

        set_active_kconv(_decode_key_b64("K_conv", k_conv_b64))
        notes.append("K_conv 已装入")
    return "；".join(notes) if notes else "blob 未含 K_agent / K_conv（明文对话 / agent）"


def _peek_raw_agent_record(
    r: "redis.Redis | None", user_id: str, agent_id: str
) -> Optional[Dict[str, Any]]:
    """读「未解密」的原始 agent record JSON，用于判断是否处于加密锁定态。"""
    if not r or not user_id or not agent_id:
        return None
    try:
        from agent.identity_system.storage import _agent_record_key

        raw = r.get(_agent_record_key(user_id, agent_id))
    except Exception:
        return None
    if not raw:
        return None
    try:
        d = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except Exception:
        return None
    return d if isinstance(d, dict) else None


def _encrypted_soul_locked(r: "redis.Redis | None", user_id: str, agent_id: str) -> bool:
    """该 agent 是加密记录且当前 K_agent 解不出 soul（soul_ciphertext 在、明文 soul 不在）。"""
    rec = _peek_raw_agent_record(r, user_id, agent_id)
    if not rec:
        return False
    return bool(rec.get("encrypted")) and bool((rec.get("soul_ciphertext") or "").strip())


def _soul_or_encrypted_placeholder(
    r: "redis.Redis | None", user_id: str, agent_id: str, soul_text: str
) -> Optional[str]:
    """soul 非空→原样返回；空但加密锁定→返回占位文案；否则 None（让调用方按原逻辑报错）。"""
    if (soul_text or "").strip():
        return soul_text
    if _encrypted_soul_locked(r, user_id, agent_id):
        return _ENCRYPTED_SOUL_PLACEHOLDER
    return None


def _resolve_soul(
    r: redis.Redis | None,
    user_id: str,
    agent: str | None,
) -> tuple[str, str, list[str], str]:
    """
    返回 (展示用 agent 标签, soul 正文, 该用户全部 agent_id 列表, 解析模式说明)。
    """
    uid = (user_id or "").strip()
    if not r or not uid:
        return (
            "",
            DEFAULT_SOUL_SEED_FOR_NEW_USER,
            [],
            "mock（--user \"\" 或未连接 Redis；SOUL 为种子正文，与平台 ensure 后缺省一致）",
        )

    ensure_user_has_at_least_one_agentf_soul(r, uid)
    ids = list_agentf_soul_agent_ids(r, uid)
    if not ids:
        raise RuntimeError(
            "ensure_user_has_at_least_one_agentf_soul 之后仍无任何 agent SOUL 键，Redis 状态异常。"
        )

    if agent is not None and str(agent).strip():
        aid = str(agent).strip()
        if aid not in ids:
            ensure_agent_soul_file_exists(r, uid, aid)
            ids = list_agentf_soul_agent_ids(r, uid)
        ensure_agent_soul_file_exists(r, uid, aid)
        text = get_agentf_text(r, uid, f"{aid}/SOUL.md")
        resolved = _soul_or_encrypted_placeholder(r, uid, aid, text)
        if resolved is None:
            raise RuntimeError(f"agent {aid!r} 的 SOUL.md 在 ensure 后仍为空。")
        locked = resolved is _ENCRYPTED_SOUL_PLACEHOLDER
        return aid, resolved, ids, "显式 --agent" + ("（加密锁定，SOUL 为占位）" if locked else "")

    chosen = ids[0]
    ensure_agent_soul_file_exists(r, uid, chosen)
    text = get_agentf_text(r, uid, f"{chosen}/SOUL.md")
    resolved = _soul_or_encrypted_placeholder(r, uid, chosen, text)
    if resolved is None:
        raise RuntimeError(f"agent {chosen!r} 的 SOUL.md 在 ensure 后仍为空。")
    locked = resolved is _ENCRYPTED_SOUL_PLACEHOLDER
    note = "自动（ensure 后字母序第一个 agent，与主对话未绑定会话一致）"
    return chosen, resolved, ids, note + ("；加密锁定，SOUL 为占位" if locked else "")


def _resolve_default_output_path(
    *, user_id: str, agent: Optional[str], conversation: Optional[str]
) -> str:
    """生成 logs/system_prompt_tests/<scenario>.md 路径——按 (user, agent, conv) 三个维度描述场景。
    `--user ""` → mock；不传 --conversation → no-conv；conversation=latest → conv-latest；
    conversation=UUID → conv-<前 8 位>。`--agent` 显式给定时附加 agent-<id>。"""
    # __file__ = .../Flops/scripts/print_system_prompt.py → 上溯到 Flops/
    out_dir = os.path.join(_FLOPS_ROOT, "logs", "system_prompt_tests")
    parts = [user_id if user_id else "mock"]
    if agent:
        parts.append(f"agent-{agent}")
    if conversation:
        parts.append("conv-latest" if conversation == "latest" else f"conv-{conversation[:8]}")
    else:
        parts.append("no-conv")
    return os.path.join(out_dir, "__".join(parts) + ".md")


def main():
    parser = argparse.ArgumentParser(description="打印 Flops 发给 LLM 的 system / 用户消息 / tools 示例")
    parser.add_argument(
        "--user",
        "-u",
        default=None,
        metavar="USER_ID",
        help='Redis 中的 user_id。不传则用环境变量 FLOPS_PRINT_SYSTEM_USER，仍为空则走 mock（不连 Redis，纯平台种子）。传空字符串等价于 mock。',
    )
    parser.add_argument(
        "--agent",
        "-a",
        default=None,
        metavar="AGENT_ID",
        help="逻辑 agent_id（<agent_id>/SOUL.md）。若指定则覆盖 --conversation 下的绑定预览。",
    )
    parser.add_argument(
        "--conversation",
        "-c",
        default=None,
        metavar="CONVERSATION_ID",
        help="可选。默认不传=模拟新对话（仅 MOCK_OPENED_PACKAGES）。传 UUID 读该会话；传 latest 则自动选该用户 updated_at 最新的一条（同 GET /api/conversations 排序）。",
    )
    parser.add_argument(
        "--list-agents",
        action="store_true",
        help="仅列出该用户下存在 SOUL 键的 agent_id，然后退出",
    )
    parser.add_argument(
        "--diag-blob",
        default=None,
        metavar="BLOB",
        help="web 端\"复制对话诊断信息\"导出的 flops-diag:v1:... blob —— 加密用户唯一可用的密钥入口。"
        "自带 user_id / bound_agent_id / conv_id 与 K_agent / K_conv：贴一个 blob 即可复现那条对话的完整请求"
        "（--user / --agent / --conversation 显式给定时优先，缺省则用 blob 里的）。形态同 scripts/dev_decrypt_diag.py。",
    )
    parser.add_argument(
        "--stdout",
        action="store_true",
        help="不写入 logs/system_prompt_tests/，照旧打到 stdout（默认按场景自动写到 .md 文件）",
    )
    args = parser.parse_args()

    # diag blob 自包含：user_id / bound_agent_id / conv_id + K_agent / K_conv 全在里面。
    # 它是加密用户唯一可用的密钥/身份来源；下面 user / agent / conversation 一律"显式参数优先，blob 兜底"。
    diag = _parse_diag_blob(args.diag_blob) if (args.diag_blob or "").strip() else None

    if args.user is not None:
        user_id = (args.user or "").strip()
    elif (os.environ.get("FLOPS_PRINT_SYSTEM_USER") or "").strip():
        # 想默认某真实用户可设环境变量 FLOPS_PRINT_SYSTEM_USER。
        user_id = os.environ["FLOPS_PRINT_SYSTEM_USER"].strip()
    elif diag:
        user_id = str(diag.get("user_id") or "").strip()
    else:
        # 不传 --user、无环境变量、无 blob：默认走 mock（user_id="" → 不连 Redis，纯平台种子）。
        user_id = ""
    r = _connect_user_redis() if user_id else None

    # agent / conversation：显式参数优先，缺省时用 blob 里的，让单贴一个 blob 即可复现那条对话。
    agent_arg = args.agent if args.agent is not None else (
        str(diag.get("bound_agent_id") or "").strip() or None if diag else None
    )
    conv_arg = args.conversation if args.conversation is not None else (
        str(diag.get("conv_id") or "").strip() or None if diag else None
    )
    # blob 带来的 conv（用户没显式 --conversation）：若加载不到就软降级成 no-conv，不硬退出。
    conv_from_blob = args.conversation is None and bool(conv_arg)

    # 装入 blob 里的 K_agent / K_conv——必须在任何 get_agentf_text / load_merged_conversation
    # 之前，加密字段才解得出。key 格式错会在这里 fail-loud。
    if diag:
        _key_note = _install_keys_from_diag(diag)
        print(
            f"# diag-blob(user={diag.get('user_id')!r}, conv={diag.get('conv_id')!r}, "
            f"agent={diag.get('bound_agent_id')!r}) → {_key_note}",
            file=sys.stderr,
        )

    # 默认把所有 print() 输出重定向到 logs/system_prompt_tests/<场景>.md；--stdout 跳过、
    # --list-agents 也跳过（那是个简短列表查询，留在 stdout 直观）。
    _out_path: Optional[str] = None
    _out_file = None
    _real_stdout = sys.stdout
    if not args.stdout and not args.list_agents:
        _out_path = _resolve_default_output_path(
            user_id=user_id,
            agent=agent_arg,
            conversation=(conv_arg or "").strip() or None,
        )
        os.makedirs(os.path.dirname(_out_path), exist_ok=True)
        _out_file = open(_out_path, "w", encoding="utf-8")
        sys.stdout = _out_file
        import atexit as _atexit
        def _finalize_output():
            try:
                sys.stdout.flush()
            except Exception:
                pass
            sys.stdout = _real_stdout
            try:
                _out_file.close()
            except Exception:
                pass
            print(f"✔ 已写入 {_out_path}", file=_real_stdout)
        _atexit.register(_finalize_output)

    if args.list_agents:
        if not user_id:
            print("错误：--list-agents 需要有效 user_id；若要列出 steven 请不要传 --user \"\"", file=sys.stderr)
            sys.exit(2)
        ensure_user_has_at_least_one_agentf_soul(r, user_id)
        ids = list_agentf_soul_agent_ids(r, user_id)
        print(f"user_id={user_id!r}")
        print("存在 agentf SOUL 键的 agent_id（字母序）：")
        for x in ids:
            print(f"  - {x}")
        if not ids:
            print("  （无）")
        sys.exit(0)

    conv_input = (conv_arg or "").strip() or None
    if conv_input and not user_id:
        print("错误：--conversation 需要有效 user_id（不要传 --user \"\")", file=sys.stderr)
        sys.exit(2)

    conversation_id: Optional[str] = None
    used_conversation_latest = False
    if conv_input:
        if conv_input.casefold() == "latest":
            if not r or not user_id:
                print("错误：--conversation latest 需要有效 user_id 与 Redis 连接", file=sys.stderr)
                sys.exit(2)
            conversation_id = _latest_conversation_id_for_user(r, user_id)
            if not conversation_id:
                print(
                    f"错误：用户 {user_id!r} 没有可列出的会话（conversations:{{user}} 为空或根键均不存在）",
                    file=sys.stderr,
                )
                sys.exit(2)
            used_conversation_latest = True
        else:
            conversation_id = conv_input

    conv_data: Dict[str, Any] = {}
    conv_redis_key = ""
    if conversation_id:
        conv_redis_key = conversation_meta_key(user_id, conversation_id)
        loaded = load_merged_conversation(r, conv_redis_key)
        if not isinstance(loaded, dict):
            if conv_from_blob:
                # blob 里那条会话已不在 Redis（被 GC / 不同库）：降级成"该 agent 的新对话"，照常出 SOUL。
                print(
                    f"# 提示：blob 里的会话 {conversation_id!r} 在 Redis 找不到，降级为 no-conv（SOUL 仍照常解出）。",
                    file=sys.stderr,
                )
                conversation_id = None
            else:
                print(f"错误：找不到会话或无法解析 Redis key {conv_redis_key!r}", file=sys.stderr)
                sys.exit(2)
        else:
            conv_data = loaded

    import server  # 触发 init_tool_registry；工具列表与 chat 请求使用同一构建函数

    if r and user_id:
        server.redis_client_user = r
        set_redis_client(r)

    # 与 chat 循环每步一致：用根 meta 覆盖会话级字段（含 session_default、技能 overlay 等）
    if conversation_id and conv_data and r and conv_redis_key:
        server._merge_conv_meta_from_redis_meta_key(conv_data, r, conv_redis_key)

    if conv_data:
        opened_packages = _normalize_opened_tool_packages(conv_data.get("opened_tool_packages"))
    else:
        opened_packages = [
            p.strip()
            for p in MOCK_OPENED_PACKAGES
            if isinstance(p, str) and p.strip().startswith("/tools/") and p.strip() != "/tools"
        ]

    skill_overlay = conv_data.get("skill_tool_package_overlay") or []
    if not isinstance(skill_overlay, list):
        skill_overlay = []
    skill_cat = conv_data.get("skill_catalog") if isinstance(conv_data.get("skill_catalog"), list) else []
    active_meta = conv_data.get("active_skill_meta") if isinstance(conv_data.get("active_skill_meta"), dict) else {}
    active_prompt = str(conv_data.get("active_skill_prompt") or "")

    package_catalog = _example_package_catalog()

    online_executors_full: List[Dict[str, Any]] = []
    executor_memory: Optional[Dict[str, Any]] = None
    session_default = ""

    if r and user_id:
        online_executors_full = server._list_online_local_executors(user_id)
        executor_memory = server._load_executor_memory(user_id)
        session_default = server._session_default_device_id_for_prompt(conv_data, online_executors_full)
        runtime_dict = _runtime_dict_like_chat(
            opened_packages=opened_packages,
            online_executors_full=online_executors_full,
            session_default_device_id=session_default,
            executor_memory=executor_memory,
            skill_catalog=list(skill_cat),
            skill_tool_package_overlay=list(skill_overlay),
            active_skill_meta=dict(active_meta),
            active_skill_prompt=active_prompt,
        )
    else:
        runtime_dict = _example_runtime_dict_no_redis(opened_packages)

    effective_opened = server._merge_opened_and_skill_overlay(opened_packages, skill_overlay)
    opened_package_prompts = get_opened_package_prompts(effective_opened)

    if agent_arg is not None and str(agent_arg).strip():
        agent_label, soul_raw, all_agent_ids, resolve_note = _resolve_soul(r, user_id, agent_arg)
    elif conversation_id and r and user_id:
        ensure_user_has_at_least_one_agentf_soul(r, user_id)
        all_agent_ids = list_agentf_soul_agent_ids(r, user_id)
        agent_label = _bound_agent_preview_readonly(r, user_id, conv_data)
        ensure_agent_soul_file_exists(r, user_id, agent_label)
        _soul_text = get_agentf_text(r, user_id, f"{agent_label}/SOUL.md")
        soul_raw = _soul_or_encrypted_placeholder(r, user_id, agent_label, _soul_text)
        if soul_raw is None:
            raise RuntimeError(f"agent {agent_label!r} 的 SOUL.md 为空。")
        _locked = soul_raw is _ENCRYPTED_SOUL_PLACEHOLDER
        resolve_note = (
            f"对话 {conversation_id!r} 绑定预览 → agent_id={agent_label!r}（只读，不写回会话；显式传 --agent 可覆盖）"
            + ("；加密锁定，SOUL 为占位" if _locked else "")
        )
    else:
        agent_label, soul_raw, all_agent_ids, resolve_note = _resolve_soul(r, user_id, None)

    if soul_raw is _ENCRYPTED_SOUL_PLACEHOLDER:
        print(
            f"# 警告：agent {agent_label!r} 为加密 agent 且未提供 diag blob —— "
            "SOUL 段为占位文案。传 --diag-blob 'flops-diag:v1:...' 可预览真实 SOUL。",
            file=sys.stderr,
        )

    _agent_profile = None
    if r and user_id and agent_label:
        _agent_profile = get_agent_profile(r, user_id, agent_label)
    _mem_sec = ""
    if r and user_id and agent_label:
        _mem_ref_platform = build_platform_system_body_for_memory_dedupe(
            package_catalog,
            runtime_dict,
            opened_package_prompts,
            glossary=runtime_dict.get("glossary"),
        )
        _mem_sec = get_agent_memory_system_section_text(
            r, user_id, agent_label, extra_reference_text=_mem_ref_platform
        )
    system_content = build_chat_system_prompt_content(
        soul_raw,
        _mem_sec,
        package_catalog,
        runtime_dict,
        opened_package_prompts,
    )

    example_user_question = "现在几点了？顺便查一下 Cursor 是否支持 Python。"

    def _format_message_metadata_for_projection(meta: dict) -> str:
        """与 server.py chat_stream 内嵌 format 一致，供 build_llm_messages_with_context_projection。"""
        parts: List[str] = []
        if meta.get("timestamp"):
            parts.append(f"sent_at={meta['timestamp']}")
        if meta.get("device_id"):
            parts.append(f"device_id={meta['device_id']}")
        for k, v in meta.items():
            if k in ("timestamp", "device_id") or v is None:
                continue
            parts.append(f"{k}={v}")
        return "; ".join(parts) if parts else ""

    if conversation_id and conv_data:
        _hist = conv_data.get("messages")
        if not isinstance(_hist, list):
            _hist = []
        llm_messages = build_llm_messages_with_context_projection(
            _hist,
            conv_data,
            format_metadata=_format_message_metadata_for_projection,
            primary_system_l1_chars=0,
            tools_schema_l1_chars=0,
        )
        # 模拟「紧接着用户又发一句」时的下一轮请求（与线上一致：system + 投影历史 + 本条 user）
        llm_messages.append({"role": "user", "content": example_user_question})
    else:
        llm_messages = [{"role": "user", "content": example_user_question}]

    has_executors = bool(online_executors_full) if (r and user_id) else bool((runtime_dict.get("online_executors") or []))
    available_tools = server.build_available_tools_for_chat(
        opened_packages,
        online_executors_full if (r and user_id) else (runtime_dict.get("online_executors") or []),
        skill_overlay_packages=skill_overlay if (r and user_id) else None,
        user_id=user_id if (r and user_id) else None,
    )

    # 输出按 markdown 语法成型：标题用 `# /## `，结构边界用 `---`，JSON 段全包在 ```json 围栏里
    # （否则 markdown preview 会把整块 JSON 揉成一长段，而且 `========` 会被当成 heading 标记）
    print("# system\n")
    print(system_content)
    print("\n---\n")
    print("# 非 system 消息（context 投影后；末条为脚本追加的示例 user）\n")
    print("```json")
    print(json.dumps(llm_messages, ensure_ascii=False, indent=2))
    print("```")
    print("\n---\n")
    print("# 工具列表（发给 LLM 的 tools 数组）\n")
    print("```json")
    print(json.dumps(available_tools, ensure_ascii=False, indent=2))
    print("```")
    print("\n---\n")
    print("> 以上即本轮请求：`messages = [system] + 非system消息`；`tools` 见上一节。")


if __name__ == "__main__":
    main()

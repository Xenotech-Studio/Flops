#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
临时测试脚本：打印「用户问了某问题」时 AI 看到的完整请求：system、用户消息、以及发给 LLM 的工具列表。

用法（在项目根目录 Flops 下）：
  python print_system_prompt.py
  python print_system_prompt.py --user steven
  python print_system_prompt.py --user steven --agent default
  python print_system_prompt.py --user steven --list-agents

说明：
- **默认用户为 steven**：不传 --user 时，若环境变量 FLOPS_PRINT_SYSTEM_USER 也未设置，则 user_id=steven 并连接 Redis。
  显式 `--user ""` 时不连 Redis；SOUL 段使用与新建用户相同的种子正文（`DEFAULT_SOUL_SEED_FOR_NEW_USER`），便于本地看结构。
- 也可通过 FLOPS_PRINT_SYSTEM_USER 覆盖默认用户（在未传 --user 时生效）。
- 连接 Redis 后会在解析前调用 ensure_user_has_at_least_one_agentf_soul：用户没有任何 agent 记录时，
  会 reconcile 旧 agentf: 键或写入 default agent（JSON + user_agents SET，与线上一致）。
- 未指定 --agent 时：在 ensure 之后取 list_agentf_soul_agent_ids 的**字母序第一个**，与主对话里
  resolve_conversation_bound_agent_id 在「未绑定/非法绑定」时的选择一致（不再单独优先 default）。

修改下方 MOCK_OPENED_PACKAGES 可改变模拟的「已打开工具包」。
"""
import argparse
import json
import os
import sys

# 保证从项目根可导入
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 模拟已打开的工具包（改这里即可换一组包做测试）
MOCK_OPENED_PACKAGES = [
    # "/tools/general",
    "/tools/web_search",
]

import redis

from agentf_storage import (
    ensure_agent_soul_file_exists,
    ensure_user_has_at_least_one_agentf_soul,
    get_agent_profile,
    get_agent_memory_system_section_text,
    get_agentf_text,
    list_agentf_soul_agent_ids,
)
from prompts import (
    DEFAULT_SOUL_SEED_FOR_NEW_USER,
    build_platform_system_body_for_memory_dedupe,
    build_system_prompt_plain_text,
    build_runtime_context_dict,
    format_agent_call_name_system_section,
    format_available_packages_block,
    format_runtime_context_for_llm,
    format_user_soul_system_section,
    REPLY_STYLE_AT_END,
)
from tools.registry import (
    get_available_domains,
    get_tool_catalog_json,
    get_opened_package_prompts,
)
from user_system.user_apis import REDIS_HOST, REDIS_PORT, REDIS_USER_DB


def _example_package_catalog():
    """使用 server 注册后的 get_available_domains()（与 server 一致）。"""
    return get_available_domains()


def _example_runtime_dict(opened_packages: list):
    """示例运行时上下文（不依赖 Redis）；tool_catalog 来自 get_tool_catalog_json，与 server 一致。"""
    tool_catalog = get_tool_catalog_json(include_root=True, include_parameters=False)
    online_executors = [
        {
            "device_id": "dev_demo_001",
            "device_name": "我的 Mac",
            "capabilities": ["executor.files.list", "executor.files.read", "executor.command.exec", "executor.cursor.agent"],
            "workspace_root": "/Users/demo/FlowSeries/Flops",
            "updated_at": "2025-02-25T10:00:00",
            "last_heartbeat_at": "2025-02-25T10:05:00",
        },
    ]
    glossary = {
        "executor": "本地执行端/执行器（桌面端或 headless runtime 注册到服务器的设备）",
        "executer": "同 executor（用户可能拼写为 executer）",
        "device_id": "执行端ID（也可称 executor_id）",
        "executor_id": "同 device_id；用于 local_* 工具定向到某台执行端",
        "default_executor_id": "当前默认/聚焦的执行端。仅一台在线或对话已绑定时有值；多台在线且未绑定时为空，此时 local_* 调用须传 executor_id。用户问「当前用的是哪台」即指此。",
        "executor.cursor.agent": "执行端已安装 Cursor CLI（cursor 在 PATH），可通过 local_cursor_agent 工具在该端运行 Cursor Agent 完成代码级任务。本系统「支持 Cursor」即指有在线执行端具备此能力。",
    }
    return build_runtime_context_dict(
        opened_tool_packages=opened_packages,
        tool_catalog=tool_catalog,
        online_executors=online_executors,
        default_executor_id="dev_demo_001",
        executor_memory=None,
        executor_selection_policy={
            "require_executor_id_when_multiple_online": True,
            "notes": "If more than one executor is online and the conversation is not device-bound, local_* calls must include executor_id.",
        },
        glossary=glossary,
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
        if not (text or "").strip():
            raise RuntimeError(f"agent {aid!r} 的 SOUL.md 在 ensure 后仍为空。")
        return aid, text, ids, "显式 --agent"

    chosen = ids[0]
    ensure_agent_soul_file_exists(r, uid, chosen)
    text = get_agentf_text(r, uid, f"{chosen}/SOUL.md")
    if not (text or "").strip():
        raise RuntimeError(f"agent {chosen!r} 的 SOUL.md 在 ensure 后仍为空。")
    return chosen, text, ids, "自动（ensure 后字母序第一个 agent，与主对话未绑定会话一致）"


def main():
    parser = argparse.ArgumentParser(description="打印 Flops 发给 LLM 的 system / 用户消息 / tools 示例")
    parser.add_argument(
        "--user",
        "-u",
        default=None,
        metavar="USER_ID",
        help='Redis 中的 user_id。不传则先用环境变量 FLOPS_PRINT_SYSTEM_USER，仍为空则用 steven。传空字符串则不连 Redis（纯平台 mock）。',
    )
    parser.add_argument(
        "--agent",
        "-a",
        default=None,
        metavar="AGENT_ID",
        help="逻辑 agent_id（<agent_id>/SOUL.md）。不传则在 ensure 后取字母序第一个 agent（与未绑定会话一致）；缺文件时会补建。",
    )
    parser.add_argument(
        "--list-agents",
        action="store_true",
        help="仅列出该用户下存在 SOUL 键的 agent_id，然后退出",
    )
    args = parser.parse_args()

    if args.user is None:
        user_id = (os.environ.get("FLOPS_PRINT_SYSTEM_USER") or "").strip() or "steven"
    else:
        user_id = (args.user or "").strip()
    r = _connect_user_redis() if user_id else None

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

    import server  # 触发 init_tool_registry；工具列表与 chat 请求使用同一构建函数

    opened_packages = [p for p in MOCK_OPENED_PACKAGES if isinstance(p, str) and p.strip().startswith("/tools/") and p.strip() != "/tools"]

    package_catalog = _example_package_catalog()
    opened_package_prompts = get_opened_package_prompts(opened_packages)
    runtime_dict = _example_runtime_dict(opened_packages)

    agent_label, soul_raw, all_agent_ids, resolve_note = _resolve_soul(r, user_id, args.agent)
    _agent_profile = None
    if r and user_id and agent_label:
        _agent_profile = get_agent_profile(r, user_id, agent_label)
    _call_for_prompt = (
        (_agent_profile or {}).get("call_name", "") if _agent_profile else ""
    )
    _mem_sec = ""
    if r and user_id and agent_label:
        _mem_ref_call = format_agent_call_name_system_section(_call_for_prompt)
        _mem_ref_platform = build_platform_system_body_for_memory_dedupe(
            package_catalog,
            runtime_dict,
            opened_package_prompts,
            glossary=runtime_dict.get("glossary"),
        )
        _mem_dedupe_extra = "\n\n".join(
            x for x in (_mem_ref_call.strip(), _mem_ref_platform) if x
        ).strip()
        _mem_sec = get_agent_memory_system_section_text(
            r, user_id, agent_label, extra_reference_text=_mem_dedupe_extra
        )
    soul_section = (
        format_agent_call_name_system_section(_call_for_prompt)
        + format_user_soul_system_section(soul_raw)
        + _mem_sec
    )

    system_content = (
        soul_section
        + build_system_prompt_plain_text(
            package_catalog=package_catalog,
            glossary=runtime_dict.get("glossary"),
        )
        + "\n\n"
        + format_available_packages_block(package_catalog)
        + "\n\n\n\nFlops 当前运行时上下文（只读，供查表使用）：\n\n"
        + format_runtime_context_for_llm(runtime_dict, opened_package_prompts=opened_package_prompts)
        + REPLY_STYLE_AT_END
    )

    example_user_question = "现在几点了？顺便查一下 Cursor 是否支持 Python。"
    llm_messages = [{"role": "user", "content": example_user_question}]

    online_executors = runtime_dict.get("online_executors") or []
    has_executors = bool(online_executors)
    available_tools = server.build_available_tools_for_chat(opened_packages, online_executors)

    sep = "=" * 60
    print("# Flops 发给 LLM 的完整请求示例（system + 用户消息 + tools）")
    print(f"# 已打开工具包: {opened_packages}")
    print(f"# 有在线执行端: {has_executors}")
    print(f"# 示例用户问题: {example_user_question}")
    _uid_disp = repr(user_id) if user_id else "（未设置，未连 Redis）"
    print(f"# user_id: {_uid_disp}")
    if _agent_profile is not None:
        _dn_disp = repr(_agent_profile.get("display_name") or "")
        _cn_disp = repr(_agent_profile.get("call_name") or "")
    else:
        _dn_disp = _cn_disp = "（未连 Redis 或未读）"
    print(f"# agent: {agent_label!r} ｜ SOUL 解析: {resolve_note}")
    print(f"# agent profile: display_name={_dn_disp} call_name={_cn_disp}")
    if all_agent_ids:
        print(f"# 该用户全部 agent_id（SOUL 键）: {', '.join(all_agent_ids)}")
    print(f"# SOUL 段非空: {bool((soul_raw or '').strip())}（平台 core 固定为「上文 SOUL」衔接，无无-SOUL 分支）")
    print(sep)
    print("\n【system】\n")
    print(system_content)
    print(sep)
    print("\n【用户消息】\n")
    print(json.dumps(llm_messages[0], ensure_ascii=False, indent=2))
    print(sep)
    print("\n【发给 LLM 的工具列表】\n")
    print(json.dumps(available_tools, ensure_ascii=False, indent=2))
    print(sep)
    print("\n# 以上即本轮请求：messages = [system] + llm_messages，tools = 上表。")


if __name__ == "__main__":
    main()

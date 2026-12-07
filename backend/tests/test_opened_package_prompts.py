"""产品层已开工具包提示词汇总测试：验证本地代码引用格式说明的条件注入、去重与一致性。"""
from __future__ import annotations

from typing import Any, Dict, List

import pytest

from agent.conversation_system.flops_session import FlopsSession
from agent.llm_system.prompts import (
    RUNTIME_CONTEXT_HEADING,
    build_chat_system_prompt_content,
    build_runtime_context_dict,
    format_runtime_context,
)
from agent.tools import (
    DOMAIN_INFO,
    get_available_domains,
    get_opened_package_prompts,
    get_tool_catalog_json,
    init_tool_registry,
)
from agent.tools.chat_toolset import _merge_opened_and_skill_overlay
from agent.tools.on_executor.meta import PACKAGES as ON_EXECUTOR_PACKAGES
from agent.tools.registry import (
    LOCAL_CODE_REF_PROMPT,
    get_opened_package_prompts as registry_get_opened_package_prompts,
)
from agent.tools.subagent.meta import PACKAGES as SUBAGENT_PACKAGES
from agent.tools.subagent.x_research_schema import BRIEFING as X_RESEARCH_BRIEFING
from flops_agent import Runtime
from flops_agent.tools import DEFAULT_REGISTRY

BASIC_PKG = "/tools/on_executor/basic"
SUBAGENT_PKG = "/tools/subagent"
REF_MARKER = "[[ref:/absolute/path.js:40-52:dev_abc123]]"
REF_CARD_MARKER = "[[ref:/absolute/path.js:40-52:dev_abc123:card]]"
REF_HEADING = "**引用代码位置（`[[ref:]]` 代码引用格式，强制规则）**"


@pytest.fixture(scope="module", autouse=True)
def _ensure_registry_initialized() -> None:
    if BASIC_PKG not in DOMAIN_INFO or SUBAGENT_PKG not in DOMAIN_INFO:
        init_tool_registry()


def _runtime_ctx(opened: List[str], overlay: List[str] | None = None) -> Dict[str, Any]:
    return build_runtime_context_dict(
        opened_tool_packages=opened,
        tool_catalog=get_tool_catalog_json(include_root=True, include_parameters=False),
        online_executors=[],
        session_default_device_id=None,
        executor_memory=None,
        executor_selection_policy={},
        glossary={},
        skill_tool_package_overlay=overlay or [],
    )


def test_single_source_and_framework_unchanged() -> None:
    """说明文案仅由产品层单一常量维护；两包 meta 与框架注册表均不重复内联。"""
    assert get_opened_package_prompts is registry_get_opened_package_prompts
    assert REF_HEADING in LOCAL_CODE_REF_PROMPT
    assert REF_MARKER in LOCAL_CODE_REF_PROMPT
    assert REF_CARD_MARKER in LOCAL_CODE_REF_PROMPT

    basic_meta = next(p for p in ON_EXECUTOR_PACKAGES if p["path"] == BASIC_PKG)
    subagent_meta = next(p for p in SUBAGENT_PACKAGES if p["path"] == SUBAGENT_PKG)
    assert "[[ref:" not in basic_meta["system_prompt"]
    assert "[[ref:" not in subagent_meta["system_prompt"]

    # 框架层 opened_package_prompts 不感知产品共享规则，保持纯机制。
    assert "[[ref:" not in DEFAULT_REGISTRY.opened_package_prompts([BASIC_PKG])
    assert "[[ref:" not in DEFAULT_REGISTRY.opened_package_prompts([SUBAGENT_PKG])


def test_four_combinations_and_no_duplication() -> None:
    """四种开关组合：均未开不注入，任一开注入一次，双开（任意顺序）只注入一次。"""
    # 1. 均未打开
    assert get_opened_package_prompts([]) == ""
    assert get_opened_package_prompts(["/tools"]) == ""
    other_only = get_opened_package_prompts(["/tools/web_search", "/tools/flowdoc"])
    assert "[[ref:" not in other_only
    assert other_only == DEFAULT_REGISTRY.opened_package_prompts(["/tools/web_search", "/tools/flowdoc"])

    # 2. 仅打开 /tools/on_executor/basic
    only_basic = get_opened_package_prompts([BASIC_PKG])
    assert only_basic.count(REF_HEADING) == 1
    assert only_basic.count(REF_MARKER) == 1
    assert only_basic.count(REF_CARD_MARKER) == 1
    assert only_basic.endswith(LOCAL_CODE_REF_PROMPT.strip())

    # 3. 仅打开 /tools/subagent
    only_subagent = get_opened_package_prompts([SUBAGENT_PKG])
    assert only_subagent.count(REF_HEADING) == 1
    assert only_subagent.count(REF_MARKER) == 1
    assert only_subagent.count(REF_CARD_MARKER) == 1
    assert only_subagent.endswith(LOCAL_CODE_REF_PROMPT.strip())

    # 4. 二者同时打开（两种顺序 + 混排其他包）
    both_bs = get_opened_package_prompts([BASIC_PKG, SUBAGENT_PKG])
    both_sb = get_opened_package_prompts([SUBAGENT_PKG, BASIC_PKG])
    mixed = get_opened_package_prompts(["/tools/web_search", BASIC_PKG, "/tools/planning", SUBAGENT_PKG])

    for text in (both_bs, both_sb, mixed):
        assert text.count(REF_HEADING) == 1
        assert text.count(REF_MARKER) == 1
        assert text.count(REF_CARD_MARKER) == 1
        assert text.endswith(LOCAL_CODE_REF_PROMPT.strip())

    # 保留其他包与各包自身的原有顺序
    assert both_bs.index("## 执行端基础工具包（已打开）") < both_bs.index("## Subagent 工具包（已打开）")
    assert both_sb.index("## Subagent 工具包（已打开）") < both_sb.index("## 执行端基础工具包（已打开）")
    assert (
        mixed.index("## Web search 工具包（已打开）")
        < mixed.index("## 执行端基础工具包（已打开）")
        < mixed.index("## Planning 工具包（已打开）")
        < mixed.index("## Subagent 工具包（已打开）")
        < mixed.index(REF_HEADING)
    )


def test_original_package_prompts_integrity() -> None:
    """原两个包与其他包的正文内容完整保留，不被截断或改写。"""
    basic_base = DEFAULT_REGISTRY.opened_package_prompts([BASIC_PKG])
    subagent_base = DEFAULT_REGISTRY.opened_package_prompts([SUBAGENT_PKG])

    # basic 关键段落完整
    for snippet in (
        "## 执行端基础工具包（已打开）",
        "local_file_to_attachment_url",
        "local_url_to_workspace_file",
        "Windows 与 local_exec_command",
        "WSL2 透明执行",
        "conda / venv 环境",
        "后台模式（long-running 进程必读）",
    ):
        assert snippet in basic_base

    # subagent 关键段落与 X 研究简报完整
    for snippet in (
        "## Subagent 工具包（已打开）",
        "subagent_list_models",
        "subagent_start",
        "subagent_continue",
        "pending_question",
        X_RESEARCH_BRIEFING,
    ):
        assert snippet in subagent_base

    # 汇总结果严格等于「框架原拼接 + 共享说明」
    assert get_opened_package_prompts([BASIC_PKG]) == f"{basic_base}\n\n{LOCAL_CODE_REF_PROMPT.strip()}"
    assert get_opened_package_prompts([SUBAGENT_PKG]) == f"{subagent_base}\n\n{LOCAL_CODE_REF_PROMPT.strip()}"
    assert (
        get_opened_package_prompts([BASIC_PKG, SUBAGENT_PKG])
        == f"{basic_base}\n\n{subagent_base}\n\n{LOCAL_CODE_REF_PROMPT.strip()}"
    )


def test_explicit_open_close_transitions() -> None:
    """通过框架 Runtime.open_packages / close_packages 切换开关，状态始终正确。"""
    rt = Runtime(registry=DEFAULT_REGISTRY)
    session = FlopsSession("sess-open-close", owner_id="u-test", meta={"opened_tool_packages": []})

    assert get_opened_package_prompts(session.effective_packages).count(REF_HEADING) == 0

    # 打开 basic → 1 份
    res = rt.open_packages(session, [BASIC_PKG])
    assert res["success"] is True
    assert get_opened_package_prompts(session.effective_packages).count(REF_HEADING) == 1

    # 再打开 subagent → 仍只有 1 份
    res = rt.open_packages(session, [SUBAGENT_PKG])
    assert res["success"] is True
    assert get_opened_package_prompts(session.effective_packages).count(REF_HEADING) == 1

    # 关闭 basic（subagent 仍开）→ 保留 1 份
    res = rt.close_packages(session, [BASIC_PKG])
    assert res["success"] is True
    p_after_close_basic = get_opened_package_prompts(session.effective_packages)
    assert "## 执行端基础工具包（已打开）" not in p_after_close_basic
    assert "## Subagent 工具包（已打开）" in p_after_close_basic
    assert p_after_close_basic.count(REF_HEADING) == 1

    # 再关闭 subagent → 消失
    res = rt.close_packages(session, [SUBAGENT_PKG])
    assert res["success"] is True
    assert get_opened_package_prompts(session.effective_packages).count(REF_HEADING) == 0

    # 反向切换：先开 subagent → 再开 basic → 关 subagent（仍保留 1 份）→ 关 basic（消失）
    assert rt.open_packages(session, [SUBAGENT_PKG])["success"] is True
    assert rt.open_packages(session, [BASIC_PKG])["success"] is True
    assert get_opened_package_prompts(session.effective_packages).count(REF_HEADING) == 1
    assert rt.close_packages(session, [SUBAGENT_PKG])["success"] is True
    p_after_close_sub = get_opened_package_prompts(session.effective_packages)
    assert "## 执行端基础工具包（已打开）" in p_after_close_sub
    assert "## Subagent 工具包（已打开）" not in p_after_close_sub
    assert p_after_close_sub.count(REF_HEADING) == 1
    assert rt.close_packages(session, [BASIC_PKG])["success"] is True
    assert get_opened_package_prompts(session.effective_packages).count(REF_HEADING) == 0


def test_skill_overlay_and_mixed_opened_close() -> None:
    """skill_tool_package_overlay 单独命中、与显式开包叠加、关显式包保留 overlay 均一致。"""
    rt = Runtime(registry=DEFAULT_REGISTRY)
    session = FlopsSession(
        "sess-overlay",
        owner_id="u-test",
        meta={"opened_tool_packages": [], "skill_tool_package_overlay": [BASIC_PKG]},
    )

    # 仅 overlay 含 basic → 注入 1 次
    assert session.effective_packages == [BASIC_PKG]
    assert get_opened_package_prompts(session.effective_packages).count(REF_HEADING) == 1

    # 显式打开 subagent，同时 overlay 含 basic → 仍只注入 1 次，且保留 effective_packages 顺序
    assert rt.open_packages(session, [SUBAGENT_PKG])["success"] is True
    assert session.effective_packages == [SUBAGENT_PKG, BASIC_PKG]
    mixed_prompt = get_opened_package_prompts(session.effective_packages)
    assert mixed_prompt.count(REF_HEADING) == 1
    assert mixed_prompt.index("## Subagent 工具包（已打开）") < mixed_prompt.index("## 执行端基础工具包（已打开）")

    # 关闭显式 subagent，overlay 仍持有 basic → 仍保留 1 次
    assert rt.close_packages(session, [SUBAGENT_PKG])["success"] is True
    assert session.effective_packages == [BASIC_PKG]
    assert get_opened_package_prompts(session.effective_packages).count(REF_HEADING) == 1

    # 仅 overlay 含 subagent → 注入 1 次
    session.meta["skill_tool_package_overlay"] = [SUBAGENT_PKG]
    assert session.effective_packages == [SUBAGENT_PKG]
    assert get_opened_package_prompts(session.effective_packages).count(REF_HEADING) == 1

    # 清空 overlay → 消失
    session.meta["skill_tool_package_overlay"] = []
    assert session.effective_packages == []
    assert get_opened_package_prompts(session.effective_packages).count(REF_HEADING) == 0


def test_runtime_and_admin_preview_consistency() -> None:
    """运行时简报组装路径与管理端预览路径（build_chat_system_prompt_content）完全一致。"""
    catalog = get_available_domains()

    cases: List[tuple[List[str], List[str], int]] = [
        ([], [], 0),
        (["/tools/flowdoc"], [], 0),
        ([BASIC_PKG], [], 1),
        ([SUBAGENT_PKG], [], 1),
        ([BASIC_PKG, SUBAGENT_PKG], [], 1),
        ([SUBAGENT_PKG], [BASIC_PKG], 1),
    ]
    for opened, overlay, expected_count in cases:
        eff = _merge_opened_and_skill_overlay(opened, overlay)
        prompts_text = get_opened_package_prompts(eff)
        rt_dict = _runtime_ctx(opened, overlay)

        # 运行时 FlopsRunner.build_system_prompt 路径
        runtime_section = RUNTIME_CONTEXT_HEADING + format_runtime_context(
            rt_dict, opened_package_prompts=prompts_text,
        )
        # 管理端预览 / 记忆去重路径
        admin_system = build_chat_system_prompt_content(
            "你是测试助手。",
            "",
            catalog,
            rt_dict,
            prompts_text,
        )

        assert runtime_section in admin_system
        assert runtime_section.count(REF_HEADING) == expected_count
        assert admin_system.count(REF_HEADING) == expected_count
        assert admin_system.count(REF_MARKER) == expected_count

    # 管理端「打开全部非执行端 + 执行端包」场景（同时包含 basic 与 subagent）也只出现一次
    all_pkgs = [str(d["path"]) for d in catalog if str(d.get("path") or "").startswith("/tools/")]
    assert BASIC_PKG in all_pkgs and SUBAGENT_PKG in all_pkgs
    all_prompts = get_opened_package_prompts(all_pkgs)
    assert all_prompts.count(REF_HEADING) == 1
    assert all_prompts.count(REF_MARKER) == 1


def test_flops_runner_and_admin_builder_real_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """直接覆盖运行时 FlopsRunner.build_system_prompt 与 admin_system 实际构建路径。"""
    import server as _server  # 确保 admin_system 依赖与工具注册表已按生产口径装配
    from agent.conversation_system import flops_runner as fr_mod
    from subsystems.admin_system import api as admin_api

    _ = _server
    assert fr_mod.get_opened_package_prompts is registry_get_opened_package_prompts
    assert admin_api.get_opened_package_prompts is registry_get_opened_package_prompts

    # 1. 运行时 FlopsRunner.build_system_prompt 直接路径（含四种组合与 overlay）
    catalog = get_available_domains()
    runner = fr_mod.FlopsRunner.__new__(fr_mod.FlopsRunner)
    for opened, overlay, expected in (
        ([], [], 0),
        (["/tools/flowdoc"], [], 0),
        ([BASIC_PKG], [], 1),
        ([SUBAGENT_PKG], [], 1),
        ([BASIC_PKG, SUBAGENT_PKG], [], 1),
        ([], [BASIC_PKG], 1),
        ([], [SUBAGENT_PKG], 1),
        ([SUBAGENT_PKG], [BASIC_PKG], 1),
    ):
        eff = _merge_opened_and_skill_overlay(opened, overlay)
        runner._pkg_catalog = catalog
        runner._opened_prompts = fr_mod.get_opened_package_prompts(eff)
        runner._runtime_ctx = _runtime_ctx(opened, overlay)
        sys_text = runner.build_system_prompt("你是测试助手。", "")
        assert sys_text.count(REF_HEADING) == expected
        assert sys_text.count(REF_MARKER) == expected

    # 2. admin_system 实际预览构建函数：无执行端（仅开 subagent）与有执行端（同时开 basic + subagent）均只出现 1 次
    from fastapi.testclient import TestClient

    uid = "synthetic_admin_prompt_preview_user"
    with TestClient(_server.app):
        monkeypatch.setattr(admin_api, "_list_online_local_executors", lambda _uid: [])
        msgs_offline, _tools_off, _meta_off = admin_api._build_admin_vision_test_full_agent_like_messages_and_tools(
            uid, "", "ping"
        )
        sys_offline = str(msgs_offline[0]["content"])
        assert "## Subagent 工具包（已打开）" in sys_offline
        assert "## 执行端基础工具包（已打开）" not in sys_offline
        assert sys_offline.count(REF_HEADING) == 1
        assert sys_offline.count(REF_MARKER) == 1

        fake_executor = [{
            "device_id": "dev_synthetic_admin_1",
            "device_name": "SyntheticBox",
            "capabilities": ["executor.files.read"],
            "workspace_skills": [],
            "workspace_root": "/tmp/synthetic-ws",
        }]
        monkeypatch.setattr(admin_api, "_list_online_local_executors", lambda _uid: fake_executor)
        msgs_online, _tools_on, _meta_on = admin_api._build_admin_vision_test_full_agent_like_messages_and_tools(
            uid, "", "ping"
        )
        sys_online = str(msgs_online[0]["content"])
        assert "## Subagent 工具包（已打开）" in sys_online
        assert "## 执行端基础工具包（已打开）" in sys_online
        assert sys_online.count(REF_HEADING) == 1
        assert sys_online.count(REF_MARKER) == 1

        # 3. admin_system 当可用包目录不包含 basic/subagent 时不注入
        filtered_domains = [d for d in catalog if d.get("path") not in (BASIC_PKG, SUBAGENT_PKG)]
        monkeypatch.setattr(admin_api, "get_available_domains", lambda: filtered_domains)
        msgs_none, _tools_none, _meta_none = admin_api._build_admin_vision_test_full_agent_like_messages_and_tools(
            uid, "", "ping"
        )
        sys_none = str(msgs_none[0]["content"])
        assert sys_none.count(REF_HEADING) == 0
        assert sys_none.count(REF_MARKER) == 0


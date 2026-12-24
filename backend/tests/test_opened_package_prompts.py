"""产品层「输出格式约定」与已开工具包提示词汇总测试。

验证：
1. 常驻「## 输出格式约定」段落（附件卡片、内嵌图片、勿混 FlowDoc 语法）始终出现；
2. 本地代码引用格式说明（<flops_ref .../>）单源维护，仅在 /tools/on_executor/basic 或
   /tools/subagent 任一有效打开（显式或 skill overlay）时归入同一「## 输出格式约定」
   段落且只出现一次，不新增第二个独立标题，不重复出现在【已打开工具包的注意事项】；
3. 两包四种组合、开关切换、overlay、原包说明完整性、运行时 FlopsRunner 与管理预览一致性。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

import pytest

from agent.conversation_system.flops_session import FlopsSession
from agent.llm_system.prompts import (
    LOCAL_CODE_REF_RULE,
    OUTPUT_FORMAT_BASE_SECTION,
    build_chat_system_prompt_content,
    build_platform_system_body_for_memory_dedupe,
    build_runtime_context_dict,
    format_output_format_rules,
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
from agent.tools.subagent.meta import PACKAGES as SUBAGENT_PACKAGES
from agent.tools.subagent.x_research_schema import BRIEFING as X_RESEARCH_BRIEFING
from flops_agent import Runtime
from flops_agent.tools import DEFAULT_REGISTRY

BASIC_PKG = "/tools/on_executor/basic"
SUBAGENT_PKG = "/tools/subagent"
SECTION_HEADING = "## 输出格式约定"
NEXT_SECTION_HEADING = "## 如何回复用户的请求或提问"
REF_MARKER = '<flops_ref path="/absolute/path.js" line_start="40" line_end="52" device_id="dev_abc123"/>'
REF_CARD_MARKER = '<flops_ref path="/absolute/path.js" line_start="40" line_end="52" device_id="dev_abc123" display="card"/>'
REF_LABEL = "**引用代码位置（`<flops_ref .../>` 代码引用格式，强制规则）**"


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


def _extract_output_format_section(system_text: str) -> str:
    start = system_text.index(SECTION_HEADING)
    end = system_text.index(NEXT_SECTION_HEADING, start)
    return system_text[start:end].strip()


def _assert_permanent_rules_present(section_text: str) -> None:
    assert section_text.startswith(SECTION_HEADING)
    assert "[文件名](URL)" in section_text
    assert "当前对话的附件列表" in section_text
    assert "不保证渲染成附件卡片" in section_text
    assert "![图片说明](URL)" in section_text
    assert "客户端可直接访问" in section_text
    assert "FlowDoc" in section_text
    # 段落内部不得新增第二个 Markdown 独立标题（## / ### 等）
    headings = re.findall(r"^#{1,6}\s+.+$", section_text, flags=re.MULTILINE)
    assert headings == [SECTION_HEADING]


def test_single_source_and_framework_unchanged() -> None:
    """代码引用说明仅在 prompts.py 单源维护；两包 meta、已开包注意事项与框架注册表均不含重复文案。"""
    assert REF_LABEL in LOCAL_CODE_REF_RULE
    assert REF_MARKER in LOCAL_CODE_REF_RULE
    assert REF_CARD_MARKER in LOCAL_CODE_REF_RULE
    assert "[[ref:" not in LOCAL_CODE_REF_RULE
    assert "<flops_ref" not in OUTPUT_FORMAT_BASE_SECTION
    assert "[[ref:" not in OUTPUT_FORMAT_BASE_SECTION

    basic_meta = next(p for p in ON_EXECUTOR_PACKAGES if p["path"] == BASIC_PKG)
    subagent_meta = next(p for p in SUBAGENT_PACKAGES if p["path"] == SUBAGENT_PKG)
    assert "<flops_ref" not in basic_meta["system_prompt"]
    assert "<flops_ref" not in subagent_meta["system_prompt"]
    assert "[[ref:" not in basic_meta["system_prompt"]
    assert "[[ref:" not in subagent_meta["system_prompt"]

    # 框架层与产品层 get_opened_package_prompts 均不再把代码引用规则塞进【已打开工具包的注意事项】
    assert "<flops_ref" not in DEFAULT_REGISTRY.opened_package_prompts([BASIC_PKG])
    assert "<flops_ref" not in DEFAULT_REGISTRY.opened_package_prompts([SUBAGENT_PKG])
    assert "<flops_ref" not in get_opened_package_prompts([BASIC_PKG, SUBAGENT_PKG])
    assert "[[ref:" not in DEFAULT_REGISTRY.opened_package_prompts([BASIC_PKG])
    assert "[[ref:" not in DEFAULT_REGISTRY.opened_package_prompts([SUBAGENT_PKG])
    assert "[[ref:" not in get_opened_package_prompts([BASIC_PKG, SUBAGENT_PKG])


def test_four_combinations_and_section_ownership() -> None:
    """两包四种组合：常驻规则恒在；代码引用说明仅任一有效打开时归入同一「## 输出格式约定」段且仅一次。"""
    # 1. 均未打开
    sec_empty = format_output_format_rules([], [])
    _assert_permanent_rules_present(sec_empty)
    assert "<flops_ref" not in sec_empty
    assert "[[ref:" not in sec_empty
    assert sec_empty == OUTPUT_FORMAT_BASE_SECTION

    sec_other = format_output_format_rules(["/tools", "/tools/web_search", "/tools/flowdoc"], [])
    assert sec_other == OUTPUT_FORMAT_BASE_SECTION

    # 2. 仅打开 /tools/on_executor/basic
    sec_basic = format_output_format_rules([BASIC_PKG], [])
    _assert_permanent_rules_present(sec_basic)
    assert sec_basic.count(REF_LABEL) == 1
    assert sec_basic.count(REF_MARKER) == 1
    assert sec_basic.count(REF_CARD_MARKER) == 1
    assert sec_basic == f"{OUTPUT_FORMAT_BASE_SECTION}\n{LOCAL_CODE_REF_RULE}"

    # 3. 仅打开 /tools/subagent
    sec_subagent = format_output_format_rules([SUBAGENT_PKG], [])
    _assert_permanent_rules_present(sec_subagent)
    assert sec_subagent == sec_basic

    # 4. 二者同时打开（两种顺序 + 混排其他包）→ 仍只出现一次、与单开完全同构
    sec_both_bs = format_output_format_rules([BASIC_PKG, SUBAGENT_PKG], [])
    sec_both_sb = format_output_format_rules([SUBAGENT_PKG, BASIC_PKG], [])
    sec_mixed = format_output_format_rules(["/tools/web_search", BASIC_PKG, "/tools/planning", SUBAGENT_PKG], [])
    for sec in (sec_both_bs, sec_both_sb, sec_mixed):
        _assert_permanent_rules_present(sec)
        assert sec.count(REF_LABEL) == 1
        assert sec.count(REF_MARKER) == 1
        assert sec.count(REF_CARD_MARKER) == 1
        assert sec == sec_basic


def test_original_package_prompts_integrity_and_order() -> None:
    """原两个包与其他包的正文内容及顺序完整保留，不被截断、改写或夹带代码引用段。"""
    basic_base = get_opened_package_prompts([BASIC_PKG])
    subagent_base = get_opened_package_prompts([SUBAGENT_PKG])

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

    for snippet in (
        "## Subagent 工具包（已打开）",
        "subagent_list_models",
        "subagent_start",
        "subagent_continue",
        "pending_question",
        X_RESEARCH_BRIEFING,
    ):
        assert snippet in subagent_base

    mixed = get_opened_package_prompts(["/tools/web_search", BASIC_PKG, "/tools/planning", SUBAGENT_PKG])
    assert (
        mixed.index("## Web search 工具包（已打开）")
        < mixed.index("## 执行端基础工具包（已打开）")
        < mixed.index("## Planning 工具包（已打开）")
        < mixed.index("## Subagent 工具包（已打开）")
    )
    assert "<flops_ref" not in mixed
    assert "[[ref:" not in mixed


def test_explicit_open_close_transitions() -> None:
    """通过框架 Runtime.open_packages / close_packages 切换开关，归属与出现次数始终正确。"""
    rt = Runtime(registry=DEFAULT_REGISTRY)
    session = FlopsSession("sess-open-close", owner_id="u-test", meta={"opened_tool_packages": []})

    assert format_output_format_rules(session.opened_packages, session.overlay_packages).count(REF_LABEL) == 0

    assert rt.open_packages(session, [BASIC_PKG])["success"] is True
    assert format_output_format_rules(session.opened_packages, session.overlay_packages).count(REF_LABEL) == 1

    assert rt.open_packages(session, [SUBAGENT_PKG])["success"] is True
    assert format_output_format_rules(session.opened_packages, session.overlay_packages).count(REF_LABEL) == 1

    # 关闭 basic（subagent 仍开）→ 保留 1 次
    assert rt.close_packages(session, [BASIC_PKG])["success"] is True
    assert format_output_format_rules(session.opened_packages, session.overlay_packages).count(REF_LABEL) == 1

    # 再关闭 subagent → 消失，仅留常驻规则
    assert rt.close_packages(session, [SUBAGENT_PKG])["success"] is True
    sec_closed = format_output_format_rules(session.opened_packages, session.overlay_packages)
    _assert_permanent_rules_present(sec_closed)
    assert sec_closed.count(REF_LABEL) == 0

    # 反向：先开 subagent → 再开 basic → 关 subagent（仍 1 次）→ 关 basic（0 次）
    assert rt.open_packages(session, [SUBAGENT_PKG])["success"] is True
    assert rt.open_packages(session, [BASIC_PKG])["success"] is True
    assert format_output_format_rules(session.opened_packages, session.overlay_packages).count(REF_LABEL) == 1
    assert rt.close_packages(session, [SUBAGENT_PKG])["success"] is True
    assert format_output_format_rules(session.opened_packages, session.overlay_packages).count(REF_LABEL) == 1
    assert rt.close_packages(session, [BASIC_PKG])["success"] is True
    assert format_output_format_rules(session.opened_packages, session.overlay_packages).count(REF_LABEL) == 0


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
    assert format_output_format_rules(session.opened_packages, session.overlay_packages).count(REF_LABEL) == 1

    # 显式开 subagent + overlay 含 basic → 仍只注入 1 次
    assert rt.open_packages(session, [SUBAGENT_PKG])["success"] is True
    assert session.effective_packages == [SUBAGENT_PKG, BASIC_PKG]
    assert format_output_format_rules(session.opened_packages, session.overlay_packages).count(REF_LABEL) == 1

    # 关闭显式 subagent，overlay 仍持有 basic → 保留 1 次
    assert rt.close_packages(session, [SUBAGENT_PKG])["success"] is True
    assert session.effective_packages == [BASIC_PKG]
    assert format_output_format_rules(session.opened_packages, session.overlay_packages).count(REF_LABEL) == 1

    # 仅 overlay 含 subagent → 注入 1 次
    session.meta["skill_tool_package_overlay"] = [SUBAGENT_PKG]
    assert session.effective_packages == [SUBAGENT_PKG]
    assert format_output_format_rules(session.opened_packages, session.overlay_packages).count(REF_LABEL) == 1

    # 清空 overlay → 消失，仅留常驻规则
    session.meta["skill_tool_package_overlay"] = []
    assert session.effective_packages == []
    sec_none = format_output_format_rules(session.opened_packages, session.overlay_packages)
    _assert_permanent_rules_present(sec_none)
    assert sec_none.count(REF_LABEL) == 0


def test_runtime_runner_and_admin_preview_consistency(monkeypatch: pytest.MonkeyPatch) -> None:
    """直接覆盖真实 FlopsRunner.build_system_prompt、记忆去重参照与 admin_system 预览构建，
    验证逐字节一致且代码引用规则始终归入「## 输出格式约定」段。"""
    from fastapi.testclient import TestClient

    import server as _server
    from agent.conversation_system import flops_runner as fr_mod
    from subsystems.admin_system import api as admin_api

    catalog = get_available_domains()
    runner = fr_mod.FlopsRunner.__new__(fr_mod.FlopsRunner)

    for opened, overlay, expected in (
        ([], [], 0),
        (["/tools/flowdoc"], [], 0),
        ([BASIC_PKG], [], 1),
        ([SUBAGENT_PKG], [], 1),
        ([BASIC_PKG, SUBAGENT_PKG], [], 1),
        ([SUBAGENT_PKG, BASIC_PKG], [], 1),
        ([], [BASIC_PKG], 1),
        ([], [SUBAGENT_PKG], 1),
        ([SUBAGENT_PKG], [BASIC_PKG], 1),
    ):
        eff = _merge_opened_and_skill_overlay(opened, overlay)
        pkg_prompts = get_opened_package_prompts(eff)
        rt_dict = _runtime_ctx(opened, overlay)

        # 运行时 FlopsRunner.build_system_prompt 实际输出
        runner._pkg_catalog = catalog
        runner._opened_prompts = pkg_prompts
        runner._runtime_ctx = rt_dict
        runner_sys = runner.build_system_prompt("你是测试助手。", "")

        # 管理端预览 / run 外估算共用拼装函数（应与 FlopsRunner 逐字节一致）
        helper_sys = build_chat_system_prompt_content(
            "你是测试助手。", "", catalog, rt_dict, pkg_prompts,
        )
        # 记忆去重参照同样包含一致的输出格式约定
        dedupe_tail = build_platform_system_body_for_memory_dedupe(catalog, rt_dict, pkg_prompts)

        # 去掉人设衔接后两者主尾一致；且整体段数、常驻规则、代码引用归属严格一致
        assert SECTION_HEADING in runner_sys
        assert SECTION_HEADING in helper_sys
        assert SECTION_HEADING in dedupe_tail

        for full_text in (runner_sys, helper_sys, dedupe_tail):
            assert full_text.count(SECTION_HEADING) == 1
            assert full_text.count(REF_LABEL) == expected
            assert full_text.count(REF_MARKER) == expected
            section = _extract_output_format_section(full_text)
            _assert_permanent_rules_present(section)
            assert section.count(REF_LABEL) == expected
            assert section.count(REF_MARKER) == expected
            # 确保【已打开工具包的注意事项】及段落外不出现任何代码引用格式
            outside = full_text.replace(section, "")
            assert "<flops_ref" not in outside
            assert "[[ref:" not in outside

    # 真实 admin_system 预览构建函数测试（无执行端仅开 subagent / 有执行端同开 basic+subagent / 过滤掉两包）
    uid = "synthetic_admin_output_format_user"
    with TestClient(_server.app):
        monkeypatch.setattr(admin_api, "_list_online_local_executors", lambda _uid: [])
        msgs_offline, _tools_off, _meta_off = admin_api._build_admin_vision_test_full_agent_like_messages_and_tools(
            uid, "", "ping"
        )
        sys_offline = str(msgs_offline[0]["content"])
        assert "## Subagent 工具包（已打开）" in sys_offline
        assert "## 执行端基础工具包（已打开）" not in sys_offline
        sec_off = _extract_output_format_section(sys_offline)
        _assert_permanent_rules_present(sec_off)
        assert sys_offline.count(SECTION_HEADING) == 1
        assert sys_offline.count(REF_LABEL) == 1
        assert sec_off.count(REF_LABEL) == 1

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
        sec_on = _extract_output_format_section(sys_online)
        _assert_permanent_rules_present(sec_on)
        assert sys_online.count(SECTION_HEADING) == 1
        assert sys_online.count(REF_LABEL) == 1
        assert sec_on.count(REF_LABEL) == 1
        assert "<flops_ref" not in sys_online.replace(sec_on, "")
        assert "[[ref:" not in sys_online.replace(sec_on, "")

        # 过滤掉 basic 与 subagent 后：常驻「## 输出格式约定」仍在，但代码引用说明不出现
        filtered_domains = [d for d in catalog if d.get("path") not in (BASIC_PKG, SUBAGENT_PKG)]
        monkeypatch.setattr(admin_api, "get_available_domains", lambda: filtered_domains)
        msgs_none, _tools_none, _meta_none = admin_api._build_admin_vision_test_full_agent_like_messages_and_tools(
            uid, "", "ping"
        )
        sys_none = str(msgs_none[0]["content"])
        sec_none = _extract_output_format_section(sys_none)
        _assert_permanent_rules_present(sec_none)
        assert sys_none.count(SECTION_HEADING) == 1
        assert sys_none.count(REF_LABEL) == 0
        assert "<flops_ref" not in sys_none
        assert "[[ref:" not in sys_none

"""工具包发现与元数据汇总。

每个工具包自持一份 ``PACKAGES``（``list[dict]``，每条含 ``path`` / ``name`` /
``description`` / 可选 ``system_prompt``），随包放在包内：

* folder 包 → ``<pkg>/meta.py``（如 ``tools/flowtask/meta.py``）；
* 模块包 → 模块内联（``agent/tool_system/navigation.py``）；
* 执行端虚拟包（工具由执行端提供、服务端无 handler）→ meta-only 子包
  （``tools/skills``、``tools/subagent``、``tools/on_executor``）。

``init_tool_registry()`` 调 :func:`load_domain_info` 汇总后注入 registry ——
DOMAIN_INFO / PACKAGE_SYSTEM_PROMPTS 不再集中在 ``domain_info.py``。加新包 =
建它的 meta（含 ``PACKAGES``）+ 在 :data:`PACKAGE_META_MODULES` 里加一行。
"""
from __future__ import annotations

import importlib
import logging
from typing import Any, Dict, List, Tuple, cast

logger = logging.getLogger(__name__)

# 各工具包的元数据来源（每个暴露模块级 ``PACKAGES: list[dict]``）。
PACKAGE_META_MODULES: List[str] = [
    "agent.tool_system.navigation",          # /tools（内联）
    "agent.tool_system.flowtask.meta",       # /tools/planning
    "agent.tool_system.general.meta",        # /tools/general, /tools/astro
    "agent.tool_system.search_engine.meta",  # /tools/web_search
    "agent.tool_system.flowdoc.meta",        # /tools/flowdoc, /paper, /transcription
    "agent.tool_system.flowbase.meta",       # /tools/flowdoc/base
    "agent.tool_system.feishu_sync.meta",    # /tools/flowdoc/sync
    "agent.tool_system.flowdrive.meta",      # /tools/flowdrive
    "agent.tool_system.github.meta",         # /tools/github（直连 GitHub REST）
        "agent.tool_system.skills.meta",         # /tools/skills（执行端虚拟包）
    "agent.tool_system.subagent.meta",       # /tools/subagent（执行端虚拟包）
    "agent.tool_system.on_executor.meta",    # /tools/on_executor（分组包）+ basic/cocoder/cobrowser（执行端虚拟包）
    "agent.tool_system.on_resource_node.meta",  # /tools/on_resource_node/wechat（资源节点虚拟包）
]

# 「全部可用工具包」列表的呈现顺序（历史 DOMAIN_INFO 顺序，与前端/LLM 观感保持一致）。
# 属注册表层的展示序（非内容）；未列出的新包按发现顺序追加在末尾。
_ORDER: List[str] = [
    "/tools",
    "/tools/planning",
    "/tools/general",
    "/tools/astro",
    "/tools/web_search",
    "/tools/flowdoc",
    "/tools/flowdoc/sync",
    "/tools/flowdoc/base",
    "/tools/flowdoc/paper",
    "/tools/flowdoc/transcription",
    "/tools/skills",
    "/tools/on_executor",
    "/tools/on_executor/basic",
    "/tools/on_executor/cocoder",
    "/tools/on_executor/cobrowser",
    "/tools/on_resource_node/wechat",
    "/tools/subagent",
    "/tools/flowdrive",
    "/tools/github",
]


def iter_packages() -> List[Dict[str, Any]]:
    """导入所有已登记的包 meta，收集其 ``PACKAGES`` 条目（发现顺序）。"""
    out: List[Dict[str, Any]] = []
    for modpath in PACKAGE_META_MODULES:
        try:
            mod = importlib.import_module(modpath)
        except Exception:
            logger.exception("agent.tool_system.packages: failed to import meta module %s", modpath)
            continue
        pkgs: List[Any] = getattr(mod, "PACKAGES", None) or []
        for pkg in pkgs:
            if isinstance(pkg, dict):
                pkg = cast(Dict[str, Any], pkg)
                if pkg.get("path"):
                    out.append(pkg)
    return out


def load_domain_info() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """汇总各包 meta → ``(DOMAIN_INFO, PACKAGE_SYSTEM_PROMPTS)``，按 :data:`_ORDER` 排序。"""
    by_path: Dict[str, Dict[str, Any]] = {}
    for pkg in iter_packages():
        by_path[pkg["path"]] = pkg
    ordered = [p for p in _ORDER if p in by_path] + [p for p in by_path if p not in _ORDER]

    domain_info: Dict[str, Dict[str, Any]] = {}
    system_prompts: Dict[str, str] = {}
    for path in ordered:
        pkg = by_path[path]
        domain_info[path] = {"name": pkg["name"], "description": pkg["description"]}
        if "system_prompt" in pkg:
            system_prompts[path] = pkg["system_prompt"]
    return domain_info, system_prompts


__all__ = ["PACKAGE_META_MODULES", "iter_packages", "load_domain_info"]

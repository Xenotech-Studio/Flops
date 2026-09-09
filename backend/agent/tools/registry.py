"""产品层工具注册表壳：kernel 协议 + 产品文案组装。

协议层（ToolContext / register & get API / TOOL_REGISTRY / catalog & prompt 机制）
来自 ``flops_agent.tools.registry``（开源框架，纯机制无文案）。产品文案
（DOMAIN_INFO / PACKAGE_SYSTEM_PROMPTS）**不再集中**：每个工具包自持一份
``PACKAGES`` 元数据，由 ``tools.packages`` 发现汇总，并在 ``init_tool_registry()``
里注入 kernel 注册表。此处的 ``DOMAIN_INFO`` / ``PACKAGE_SYSTEM_PROMPTS`` 即 kernel
注册表里那两个 dict（import 时为空，init 后填满）——``from tools.registry import
DOMAIN_INFO`` 的所有旧路径不变，拿到的是同一个会被 init 填充的对象。
"""
from flops_agent.tools.registry import (
    ToolContext,
    ToolRouter,
    kwargs_adapter,
    TOOL_REGISTRY,
    register_tool,
    get_tools_for_domain,
    get_tool_handler,
    register_unified_handler,
    get_unified_handler,
    get_available_domains,
    get_tool_catalog_json,
    get_opened_package_prompts,
    DOMAIN_INFO,
    PACKAGE_SYSTEM_PROMPTS,
)
from flops_agent.tools.dispatch import dispatch_tool

__all__ = [
    "ToolContext",
    "ToolRouter",
    "dispatch_tool",
    "kwargs_adapter",
    "TOOL_REGISTRY",
    "register_tool",
    "get_tools_for_domain",
    "get_tool_handler",
    "register_unified_handler",
    "get_unified_handler",
    "get_available_domains",
    "get_tool_catalog_json",
    "get_opened_package_prompts",
    "DOMAIN_INFO",
    "PACKAGE_SYSTEM_PROMPTS",
]

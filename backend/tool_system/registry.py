"""产品侧工具注册表壳：kernel 协议 + 产品文案组装。

协议层（ToolContext / register & get API / TOOL_REGISTRY / catalog & prompt 机制）
来自 ``flops_agent.tools.registry``（开源内核，纯机制无文案）；产品文案
（DOMAIN_INFO / PACKAGE_SYSTEM_PROMPTS）来自 ``tool_system.domain_info``（本目录），
import 时注入 kernel 注册表。产品内所有 import 路径（``from tool_system.registry import ...``）
不变，行为与拆分前完全一致。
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
)
from flops_agent.tools.dispatch import dispatch_tool
import flops_agent.tools.registry as _kernel_registry

from tool_system.domain_info import DOMAIN_INFO, PACKAGE_SYSTEM_PROMPTS

# 注入产品文案到 kernel 注册表（kernel 包内为空表，此处填上产品内容）
_kernel_registry.DOMAIN_INFO.update(DOMAIN_INFO)
_kernel_registry.PACKAGE_SYSTEM_PROMPTS.update(PACKAGE_SYSTEM_PROMPTS)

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

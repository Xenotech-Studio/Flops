"""产品层工具注册表壳：kernel 协议 + 产品文案组装。

协议层（ToolContext / register & get API / TOOL_REGISTRY / catalog & prompt 机制）
来自 ``flops_agent.tools.registry``（开源框架，纯机制无文案）。产品文案
（DOMAIN_INFO / PACKAGE_SYSTEM_PROMPTS）**不再集中**：每个工具包自持一份
``PACKAGES`` 元数据，由 ``tools.packages`` 发现汇总，并在 ``init_tool_registry()``
里注入 kernel 注册表。此处的 ``DOMAIN_INFO`` / ``PACKAGE_SYSTEM_PROMPTS`` 即 kernel
注册表里那两个 dict（import 时为空，init 后填满）——``from tools.registry import
DOMAIN_INFO`` 的所有旧路径不变，拿到的是同一个会被 init 填充的对象。
"""
from typing import Any, Callable, Dict, List, Optional, cast

from flops_agent.entities.contracts import DispatchRecord
from flops_agent.tools import (
    ToolContext as _KernelToolContext,
    kwargs_adapter,
    TOOL_REGISTRY,
    register_tool,
    get_tools_for_domain,
    get_tool_handler,
    register_unified_handler as _register_unified_handler,
    get_unified_handler,
    get_available_domains,
    get_tool_catalog_json,
    get_opened_package_prompts,
    DOMAIN_INFO,
    PACKAGE_SYSTEM_PROMPTS,
    dispatch_tool,
)


class ToolContext(_KernelToolContext):
    """Flops adapter for the kernel's neutral session-scoped context."""

    def __init__(
        self,
        user_id: str,
        conversation_id: str,
        function_name: str,
        tool_domains: List[str],
        client_ip: Optional[str] = None,
        stream_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
        authorization: Optional[str] = None,
        request_id: Optional[str] = None,
        registry: Optional[Any] = None,
        session: Optional[Any] = None,
        runtime: Optional[Any] = None,
        run_id: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        resume_of: Optional[DispatchRecord] = None,
        origin_device_id: str = "",
    ) -> None:
        self.origin_device_id = origin_device_id
        super().__init__(
            user_id=user_id,
            session_id=conversation_id,
            function_name=function_name,
            tool_domains=tool_domains,
            client_ip=client_ip,
            stream_sink=stream_sink,
            authorization=authorization,
            request_id=request_id,
            registry=registry,
            session=session,
            runtime=runtime,
            run_id=run_id,
            tool_call_id=tool_call_id,
            resume_of=resume_of,
        )

    @property
    def conversation_id(self) -> str:
        """Legacy Flops name confined to the product adapter."""
        return self.session_id


def register_unified_handler(
    domain_path: str,
    tool_name: str,
    adapter: Callable[[Dict[str, Any], ToolContext], Any],
) -> None:
    """Register a Flops-shaped adapter through the neutral kernel protocol."""
    _register_unified_handler(
        domain_path,
        tool_name,
        cast(Callable[[Dict[str, Any], _KernelToolContext], Any], adapter),
    )


# This protocol is implemented by product executors whose context retains the
# legacy conversation alias. The boundary cast is confined to this adapter.
ToolRouter = Any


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

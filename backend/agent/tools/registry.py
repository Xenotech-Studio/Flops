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
    get_opened_package_prompts as _kernel_get_opened_package_prompts,
    DOMAIN_INFO,
    PACKAGE_SYSTEM_PROMPTS,
    dispatch_tool,
)

_LOCAL_CODE_REF_PACKAGES = frozenset({
    "/tools/on_executor/basic",
    "/tools/subagent",
})

LOCAL_CODE_REF_PROMPT = """**引用代码位置（`[[ref:]]` 代码引用格式，强制规则）**
凡是你的回复要把用户的注意力指向某处具体代码位置（文件 + 行号），只要已能确定绝对路径、行号与 device_id，就必须在回复中内嵌如下标记，而不是贴 markdown 代码块或写纯文字路径：`[[ref:/absolute/path.js:40-52:dev_abc123]]`。格式为：文件在目标设备上的绝对路径、行号区间（**1 基、含端点**，单行可写 `40-40`）、该文件所在的 **device_id**。**即使你刚 grep 到或读过该段内容，也不要改用代码块去"展示"它**——用引用标记。仅当无法确定路径/行号/device_id 时才退回文字描述。
可选第 5 段指定显示模式：`[[ref:/absolute/path.js:40-52:dev_abc123:card]]` 会渲染成**代码片段卡片**（server 自动回读该行段当前内容作卡片正文，用户直接看到代码，无需你另贴代码块）；不带该段（或写 `:inline`）则是默认的**行内 pill**（只显示"文件名:行号"，点开才看内容）。要让用户一眼看到那几行代码就用 `:card`，只是顺带指路就用行内。"""


def get_opened_package_prompts(opened_packages: List[str]) -> str:
    """汇总当前有效已开工具包的系统说明（产品层统一出口）。

    先保留框架注册表对各包独立说明的原有顺序与内容；当 ``/tools/on_executor/basic``
    或 ``/tools/subagent`` 任一有效打开时，在末尾追加一次本地代码引用格式说明
    （二者同时打开也只出现一次，均未打开时不注入）。
    """
    base = _kernel_get_opened_package_prompts(opened_packages)
    normalized = {
        p.strip()
        for p in opened_packages
        if p and p.strip() != "/tools"
    }
    if normalized & _LOCAL_CODE_REF_PACKAGES:
        ref_prompt = LOCAL_CODE_REF_PROMPT.strip()
        return f"{base}\n\n{ref_prompt}" if base else ref_prompt
    return base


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
    "LOCAL_CODE_REF_PROMPT",
    "DOMAIN_INFO",
    "PACKAGE_SYSTEM_PROMPTS",
]

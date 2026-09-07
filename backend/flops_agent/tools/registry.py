"""工具注册表 - 基于路径的工具导航系统（协议层 / kernel）。

本模块为纯协议：ToolContext、kwargs_adapter、register/get API、TOOL_REGISTRY、
catalog/prompt 读取机制。**不含任何产品文案**——DOMAIN_INFO 与
PACKAGE_SYSTEM_PROMPTS 由产品侧 ``tools.domain_info`` 持有，在
``tools.registry``（产品壳）中组装注入；kernel 包内两者均为空表。

工具路径结构（产品侧当前实例）：
/tools - 根路径，显示导航工具与记忆检索
/tools/planning - Planning 工具包（计划与任务）
/tools/general - 通用工具包（时间等）
/tools/astro - 天文工具包（月相等）
/tools/web_search - Web search 工具包
/tools/on_executor/basic - 执行端基础工具包
/tools/on_executor/coding - 执行端编程工具包（Cursor Agent）
/tools/skills - Skills 工具包
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Protocol, cast, runtime_checkable


# ---------------------------------------------------------------------------
# 统一工具调用协议（kernel dispatch protocol）
#
# 目标：dispatcher 只认一种 handler 签名 —— ``handler(arguments: dict, ctx) -> dict``，
# 不再持有任何具体工具的参数形状。ctx 只承载「协议级」请求数据，绝不含任何
# 业务（Flow-family）字段；业务上下文（flowdoc 配置 / LLM key 等）由产品侧
# 的注册 adapter 自行解析，不经过 kernel。
# ---------------------------------------------------------------------------
@dataclass
class ToolContext:
    """协议级工具调用上下文。仅含请求维度的通用数据，可整体进 kernel。

    产品侧 adapter 从这里取 user_id / conversation_id / stream_sink 等协议字段，
    业务配置（如 flowdoc base_url、litellm key）由 adapter 直接调用产品 helper 解析，
    不放进 ctx —— 保持 kernel 无业务污染。
    """
    user_id: str
    conversation_id: str
    function_name: str
    tool_domains: List[str]
    client_ip: Optional[str] = None
    stream_sink: Optional[Callable[[Dict[str, Any]], None]] = None
    flops_authorization: Optional[str] = None
    request_id: Optional[str] = None
    # 本次运行的 AgentContext（同一 run）。产品 adapter 借它取运行期状态
    # （如当前已打开的工具包），从而不必闭包捕获请求变量 —— executor 因此
    # 能是长生命周期对象。kernel 自身不读它。
    agent_ctx: Optional[Any] = None


def kwargs_adapter(fn: Callable[..., Any]) -> Callable[[Dict[str, Any], "ToolContext"], Any]:
    """把「按 arguments 键名收 **kwargs」的业务 handler 包成统一签名 ``(arguments, ctx)``。

    行为对齐历史 dispatcher 的通用分支：arguments 为 dict 时展开成 kwargs；
    仅当 fn 签名含 ``stream_sink`` 或 ``**kwargs`` 时注入 ctx.stream_sink，避免无关工具
    因多余参数报错。arguments 非 dict 时按位置单参调用（历史 ``handler(arguments)``）。
    """
    async def _adapter(arguments: Dict[str, Any], ctx: "ToolContext") -> Any:
        if isinstance(arguments, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型声明是契约，实际调用方可能违反（见下方 fn(arguments) 分支）
            kwargs = dict(arguments)
            if ctx.stream_sink is not None:
                try:
                    sig = inspect.signature(fn)
                    if "stream_sink" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        kwargs["stream_sink"] = ctx.stream_sink
                except (ValueError, TypeError):
                    pass
            return await fn(**kwargs)
        return await fn(arguments)

    return _adapter


@runtime_checkable
class ToolRouter(Protocol):
    """产品侧「工具路由」实现的协议（kernel dispatch 前置的路由层）。

    kernel dispatcher 用它决定某工具走**远程执行端（executor）**还是**本地注册表
    handler**。executor 路由的全部实现细节（WS 协议、设备发现/在线/能力校验、
    skill 与 subagent prep、敏感命令扫描、run_tool 下发与流式结果中继、resume 兜底
    等）都藏在 ``dispatch_to_executor`` 背后，kernel 完全不感知——它只认这两个方法。

    产品在构造 dispatcher 时注入一个实现本协议的对象；未注入（None）等价于
    「没有执行端路由」，所有工具走注册表。
    """

    def is_executor_routed(self, function_name: str) -> bool:
        """该工具是否应路由到远程执行端（而非本地注册表 handler）。"""
        ...

    async def dispatch_to_executor(self, tool_call: Any, arguments: Any, ctx: "ToolContext") -> Any:
        """把工具下发到执行端并返回结果（协议保证：executor 路由工具必然在此 return，
        不会落回注册表）。所需请求上下文（function_name / tool_domains / user_id /
        conversation_id / stream_sink）从 ctx 取。"""
        ...


# 工具包元信息（用于给 Agent 展示目录结构）。
# **kernel 内为空表**：产品侧在 init 时从 ``tools.domain_info`` 注入。
DOMAIN_INFO: Dict[str, Dict[str, Any]] = {}

# 各工具包的系统提示片段：打开该包时注入到 system。键为 path，与 DOMAIN_INFO 一致。
# **kernel 内为空表**：产品侧在 init 时注入。
PACKAGE_SYSTEM_PROMPTS: Dict[str, str] = {}


# 工具注册表结构
# 每个工具包含：
# - domain_path: 工具所在的路径（如 "/tools/planning"）
# - tool_def: litellm 工具定义
# - handler: 工具执行函数

TOOL_REGISTRY: Dict[str, Dict[str, Dict[str, Any]]] = {}

def register_tool(
    domain_path: str, tool_name: str, tool_def: Dict[str, Any],
    handler: Optional[Callable[..., Any]] = None,
) -> None:
    """
    注册工具到注册表

    Args:
        domain_path: 工具所在的路径，如 "/tools/planning"
        tool_name: 工具名称
        tool_def: litellm 工具定义（包含 type, function 等）
        handler: 工具执行函数（可选）
    """
    if domain_path not in TOOL_REGISTRY:
        TOOL_REGISTRY[domain_path] = {}

    tool_def_with_handler = tool_def.copy()
    if handler:
        tool_def_with_handler["_handler"] = handler

    TOOL_REGISTRY[domain_path][tool_name] = tool_def_with_handler

def get_tools_for_domain(domain_path: str) -> List[Dict[str, Any]]:
    """
    获取指定路径下的所有工具（litellm 格式）——**精确匹配该 path，不收集子包**。

    嵌套约定：子包（如 ``/tools/flowdoc/sync``）的工具只有在该子包路径**被显式打开**后才可用；
    打开父包 ``/tools/flowdoc`` 只会在「全部可用工具包」列表里露出子包简介，不放出子包工具。
    """
    tools: List[Dict[str, Any]] = []
    defs = TOOL_REGISTRY.get(domain_path)
    if defs is not None:
        for _tool_name, tool_def in defs.items():
            tool_litellm = {k: v for k, v in tool_def.items() if not k.startswith("_")}
            tools.append(tool_litellm)
    return tools

def get_tool_handler(domain_path: str, tool_name: str) -> Optional[Callable[..., Any]]:
    """
    获取工具的执行函数

    Args:
        domain_path: 工具路径
        tool_name: 工具名称

    Returns:
        function: 工具执行函数，如果不存在返回 None
    """
    if domain_path in TOOL_REGISTRY:
        if tool_name in TOOL_REGISTRY[domain_path]:
            return TOOL_REGISTRY[domain_path][tool_name].get("_handler")
    return None


def register_unified_handler(
    domain_path: str, tool_name: str, adapter: Callable[[Dict[str, Any], "ToolContext"], Any],
) -> None:
    """给已注册工具挂上统一签名 ``(arguments, ctx)`` 的 adapter（``_uhandler``）。

    dispatcher 优先走 ``_uhandler``；产品侧迁移时逐个工具挂上，未挂的仍走历史分支。
    需在该工具已 register_tool 之后调用（同一 domain/tool 条目）。
    """
    entry = TOOL_REGISTRY.get(domain_path, {}).get(tool_name)
    if entry is None:
        raise KeyError(f"register_unified_handler: tool not registered: {domain_path}/{tool_name}")
    entry["_uhandler"] = adapter


def get_unified_handler(domain_path: str, tool_name: str) -> Optional[Callable[..., Any]]:
    """取工具的统一签名 adapter（``_uhandler``），不存在返回 None。"""
    if domain_path in TOOL_REGISTRY:
        if tool_name in TOOL_REGISTRY[domain_path]:
            return TOOL_REGISTRY[domain_path][tool_name].get("_uhandler")
    return None

def get_available_domains() -> List[Dict[str, Any]]:
    """
    获取所有可用的工具包（子路径）

    Returns:
        list: 可用工具包列表，每个元素包含 name, path, description
    """
    domains: List[Dict[str, Any]] = []

    # 「分组包」：自身不带工具，价值在于一条总述简介 + 打开后放出的子包索引
    # （如 /tools/on_executor 之于 basic / terminal / browser）。没有这一条的话，
    # 无工具的包会被下面的 TOOL_REGISTRY 判据整个滤掉 —— 父包不进目录，
    # 子包的 parent_of() 就找不到父，折叠层级也就无从谈起（见 llm_system/prompts.py
    # 的 format_available_packages_block：父子关系按路径前缀判，且父必须在目录里）。
    group_paths = {
        p.rsplit("/", 1)[0]
        for p in DOMAIN_INFO
        if p.count("/") > 1 and p.rsplit("/", 1)[0] in DOMAIN_INFO
    }

    for path, info in DOMAIN_INFO.items():
        if path == "/tools":
            continue
        has_tools = bool(TOOL_REGISTRY.get(path))
        if has_tools or path in group_paths:
            domains.append({
                "path": path,
                "name": info["name"],
                "description": info["description"]
            })

    return domains


def get_tool_catalog_json(*, include_root: bool = True, include_parameters: bool = False) -> Dict[str, Any]:
    """
    导出「工具包目录结构」JSON，用于直接注入给 Agent。

    注意：这是对现有 TOOL_REGISTRY 的序列化视图，不要求工具包一定由 JSON 文件维护。

    Returns:
        dict: JSON 可序列化目录结构
    """
    packages: List[Dict[str, Any]] = []
    domain_paths = sorted(TOOL_REGISTRY.keys())
    for path in domain_paths:
        if not include_root and path == "/tools":
            continue
        info = DOMAIN_INFO.get(path, {"name": path, "description": ""})
        tools: List[Dict[str, Any]] = []
        for _tool_name, tool_def in TOOL_REGISTRY.get(path, {}).items():
            fn = cast(Dict[str, Any], tool_def.get("function") or {})
            tool_item: Dict[str, Any] = {
                "name": fn.get("name") or _tool_name,
                "description": fn.get("description") or "",
            }
            if include_parameters:
                tool_item["parameters"] = fn.get("parameters") or {}
            tools.append(tool_item)

        # 如果路径下没有工具则跳过（避免向 Agent 暴露空包）
        if not tools:
            continue

        packages.append(
            {
                "path": path,
                "name": info.get("name") or path,
                "description": info.get("description") or "",
                "tools": sorted(tools, key=lambda x: x.get("name", "")),
            }
        )

    return {"root": "/tools", "packages": packages}


def get_opened_package_prompts(opened_packages: List[str]) -> str:
    """
    根据当前已打开的工具包路径，拼接各包的系统提示片段（用于按需注入 system）。
    仅当某包在 PACKAGE_SYSTEM_PROMPTS 中有非空内容时才追加。
    """
    parts: List[str] = []
    for path in opened_packages or []:
        if not path or path == "/tools":
            continue
        prompt = PACKAGE_SYSTEM_PROMPTS.get(path, "").strip()
        if prompt:
            parts.append(prompt)
    if not parts:
        return ""
    return "\n\n".join(parts)

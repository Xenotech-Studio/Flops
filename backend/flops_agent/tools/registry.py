"""工具注册表 —— 按路径分包的工具目录（协议层 / framework）。

一个 :class:`ToolRegistry` 里有三样东西：

* **包**（``register_package``）：路径、名字、说明、可选的包提示词（打开该包时注入 system）。
  不带工具的"分组包"也可以登记，它的价值是一条总述 + 打开后露出子包索引。
* **工具**（``register_tool``）：挂在某个包路径下的 litellm 工具定义 + handler；
  ``register_unified_handler`` 给它挂统一签名 ``(arguments, ctx)`` 的 adapter。
* **视图**：目录 JSON、可开的包列表、已开包的提示词 —— 都是对上面两样的只读投影。

注册表是 ``Runtime`` 持有的对象（``Runtime(registry=…)``），同进程两个 Runtime 可以各用各的。
``DEFAULT_REGISTRY`` 是模块级默认实例；``register_tool`` 等模块级函数和 ``TOOL_REGISTRY`` /
``DOMAIN_INFO`` / ``PACKAGE_SYSTEM_PROMPTS`` 三个名字都指向它，给"只用一份"的产品层省事。
**不含任何产品文案**：包的名字、说明、提示词全由产品层登记。
"""
from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Protocol, Set, cast, runtime_checkable

logger = logging.getLogger(__name__)


#: ``register_tool(route=…)`` 的框架已知取值：工具在远程执行端上跑（经 ToolRouter 投递）。
ROUTE_EXECUTOR = "executor"


# ---------------------------------------------------------------------------
# 统一工具调用协议（framework dispatch protocol）
#
# 目标：dispatcher 只认一种 handler 签名 —— ``handler(arguments: dict, ctx) -> dict``，
# 不再持有任何具体工具的参数形状。ctx 只承载「协议级」请求数据，绝不含任何
# 业务（Flow-family）字段；业务上下文（flowdoc 配置 / LLM key 等）由产品层
# 的注册 adapter 自行解析，不经过 framework。
# ---------------------------------------------------------------------------
@dataclass
class ToolContext:
    """协议级工具调用上下文。仅含请求维度的通用数据，可整体进 framework。

    产品层 adapter 从这里取 user_id / conversation_id / stream_sink 等协议字段，
    业务配置（如 flowdoc base_url、litellm key）由 adapter 直接调用产品 helper 解析，
    不放进 ctx —— 保持 framework 无业务污染。
    """
    user_id: str
    conversation_id: str
    function_name: str
    tool_domains: List[str]
    client_ip: Optional[str] = None
    stream_sink: Optional[Callable[[Dict[str, Any]], None]] = None
    authorization: Optional[str] = None
    request_id: Optional[str] = None
    #: 本次分发用的注册表（``Runtime.registry``）。None = 模块默认实例。
    registry: Optional["ToolRegistry"] = None
    #: 本次 run 的会话与运行时（框架工具如开关包要改会话状态并落盘）。run 外调用可为 None。
    session: Optional[Any] = None
    runtime: Optional[Any] = None
    #: 本次调用所属的 run 与 LLM 生成的调用 id（派发登记的键）。run 外调用为 None。
    run_id: Optional[str] = None
    tool_call_id: Optional[str] = None
    #: 续派：上一进程已把这次调用派出去过，这是当时登记的派发记录（含执行器经
    #: :meth:`record_dispatch` 追加的远端任务号等）。None = 正常首次派发。
    #: 远端执行器据此复用旧任务号、不重发 —— 重发就是重复执行。
    resume_of: Optional[Dict[str, Any]] = None

    def record_dispatch(self, **fields: Any) -> None:
        """把派发事实（远端 task_id、目标设备…）合并进本次调用的派发记录。

        进程若死在工具执行期间，续起的 run 经 ``resume_of`` 拿回这些字段。无 run /
        store 不支持登记时静默 —— 登记是副轨，不该影响调用本身。
        """
        store = getattr(self.runtime, "run_store", None) if self.runtime is not None else None
        recorder = getattr(store, "record_dispatch", None)
        if recorder is None or not self.run_id or not self.tool_call_id:
            return
        try:
            recorder(self.run_id, self.tool_call_id, dict(fields))
        except Exception:
            logger.warning("record_dispatch failed run=%s call=%s", self.run_id, self.tool_call_id, exc_info=True)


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
            result: Any = fn(**kwargs)
        else:
            result = fn(arguments)
        if inspect.isawaitable(result):          # 同步函数也能当工具（扁平 tools=[fn] 的写法）
            result = await result
        return result

    return _adapter


@runtime_checkable
class ToolRouter(Protocol):
    """产品层的「远程执行端」投递实现（framework dispatch 的路由出口）。

    **哪个工具归执行端由注册表回答**（工具登记时的 ``route`` 标注，见
    :meth:`ToolRegistry.is_executor_routed`）；本协议只负责「怎么送过去」：WS 协议、
    设备发现 / 在线 / 能力校验、run_tool 下发与流式结果中继等全藏在
    ``dispatch_to_executor`` 背后，framework 不感知。

    ``is_executor_routed`` 是产品层的**追加**判定（可选）：注册表说不归执行端时再问它一次，
    给尚未登记进注册表的历史工具留口。未注入 router（None）而工具又标了执行端路由，
    dispatch 直接返回错误 —— 不会误落本地 handler。
    """

    def is_executor_routed(self, function_name: str) -> bool:
        """（可选）注册表之外的追加判定：该工具是否也该送执行端。"""
        ...

    async def dispatch_to_executor(self, tool_call: Any, arguments: Any, ctx: "ToolContext") -> Any:
        """把工具下发到执行端并返回结果（协议保证：executor 路由工具必然在此 return，
        不会落回注册表）。所需请求上下文（function_name / tool_domains / user_id /
        conversation_id / stream_sink）从 ctx 取。"""
        ...


class ToolRegistry:
    """一份工具目录：包（路径 → 名字/说明/提示词）+ 工具（路径 → 名字 → 定义与 handler）。"""

    def __init__(self) -> None:
        #: 包元信息：path → {"name", "description"}。目录展示与"可开的包"列表都从这里来。
        self.packages: Dict[str, Dict[str, Any]] = {}
        #: 各包的系统提示片段：打开该包时注入 system。键为 path。
        self.package_prompts: Dict[str, str] = {}
        #: 工具：path → tool_name → litellm 工具定义（内含 ``_handler`` / ``_uhandler`` /
        #: ``_requires`` / ``_hidden_when``；下划线键不上 wire）。
        self.tools: Dict[str, Dict[str, Dict[str, Any]]] = {}
        #: 包级能力要求：path → 标签列表。产品层当前能力（``Runner.available_capabilities``）
        #: 缺任一标签，整个包不可见（如"执行端包只在有执行端在线时出现"）。
        self.package_requires: Dict[str, List[str]] = {}

    # ── 登记 ─────────────────────────────────────────────────────────────
    def register_package(
        self, path: str, *, name: str, description: str, system_prompt: Optional[str] = None,
        requires: Optional[List[str]] = None,
    ) -> None:
        """登记一个包（路径、名字、说明、可选提示词、可选能力要求）。重复登记覆盖。"""
        self.packages[path] = {"name": name, "description": description}
        if system_prompt is not None:
            self.package_prompts[path] = system_prompt
        if requires is not None:
            self.package_requires[path] = list(requires)

    def register_tool(
        self, domain_path: str, tool_name: str, tool_def: Dict[str, Any],
        handler: Optional[Callable[..., Any]] = None, *,
        requires: Optional[List[str]] = None, hidden_when: Optional[List[str]] = None,
        route: Optional[str] = None,
    ) -> None:
        """把一个 litellm 工具定义挂到 ``domain_path`` 下；``handler`` 是执行函数（可选）。

        ``requires``：产品层能力缺任一标签则本工具不可见（如需要某个执行端能力）；
        ``hidden_when``：产品层能力含任一标签则本工具多余、不可见（如模型自己能看图就不给读图工具）；
        ``route``：这个工具在哪里跑。None = 本进程的 handler；:data:`ROUTE_EXECUTOR` = 送远程执行端
        （dispatch 经 ``ToolRouter.dispatch_to_executor`` 投递，本进程不需要 handler）；产品层也可用
        自己的字符串标别的通道（如资源节点），由产品层的执行器识别。**定义工具时标好路由，分流就归
        框架** —— 不必再维护「哪些名字归执行端」的名单。
        """
        if domain_path not in self.tools:
            self.tools[domain_path] = {}
        tool_def_with_handler = tool_def.copy()
        if handler:
            tool_def_with_handler["_handler"] = handler
        if requires is not None:
            tool_def_with_handler["_requires"] = list(requires)
        if hidden_when is not None:
            tool_def_with_handler["_hidden_when"] = list(hidden_when)
        if route is not None:
            tool_def_with_handler["_route"] = str(route)
        self.tools[domain_path][tool_name] = tool_def_with_handler

    def annotate_tool(
        self, domain_path: str, tool_name: str, *,
        requires: Optional[List[str]] = None, hidden_when: Optional[List[str]] = None,
        route: Optional[str] = None,
    ) -> None:
        """给已注册工具补能力标签 / 路由（产品层按表统一打标时用）。"""
        entry = self.tools.get(domain_path, {}).get(tool_name)
        if entry is None:
            raise KeyError(f"annotate_tool: tool not registered: {domain_path}/{tool_name}")
        if requires is not None:
            entry["_requires"] = list(requires)
        if hidden_when is not None:
            entry["_hidden_when"] = list(hidden_when)
        if route is not None:
            entry["_route"] = str(route)

    # ── 路由查询 ─────────────────────────────────────────────────────────
    def route_of(self, function_name: str) -> Optional[str]:
        """工具登记时标的路由（None = 本进程 handler）。同名工具以先登记的包为准。"""
        for defs in self.tools.values():
            entry = defs.get(function_name)
            if entry is not None:
                route = entry.get("_route")
                return str(route) if route else None
        return None

    def is_executor_routed(self, function_name: str) -> bool:
        """该工具是否登记为送远程执行端。"""
        return self.route_of(function_name) == ROUTE_EXECUTOR

    def domain_of(self, function_name: str) -> Optional[str]:
        """工具所在的包路径（先登记者优先），未登记返回 None。给「先开包再用」的门禁用。"""
        for path, defs in self.tools.items():
            if function_name in defs:
                return path
        return None

    def register_unified_handler(
        self, domain_path: str, tool_name: str, adapter: Callable[[Dict[str, Any], "ToolContext"], Any],
    ) -> None:
        """给已注册工具挂上统一签名 ``(arguments, ctx)`` 的 adapter（``_uhandler``）。
        dispatcher 优先走 ``_uhandler``；未挂的用 ``kwargs_adapter`` 现场包装。"""
        entry = self.tools.get(domain_path, {}).get(tool_name)
        if entry is None:
            raise KeyError(f"register_unified_handler: tool not registered: {domain_path}/{tool_name}")
        entry["_uhandler"] = adapter

    # ── 查询 ─────────────────────────────────────────────────────────────
    def tools_for_domain(self, domain_path: str) -> List[Dict[str, Any]]:
        """``domain_path`` 下的工具（litellm 格式）——**精确匹配该 path，不收集子包**。
        子包的工具只有在该子包路径被显式打开后才可用；打开父包只露出子包简介。"""
        tools: List[Dict[str, Any]] = []
        defs = self.tools.get(domain_path)
        if defs is not None:
            for _tool_name, tool_def in defs.items():
                tools.append({k: v for k, v in tool_def.items() if not k.startswith("_")})
        return tools

    def tool_handler(self, domain_path: str, tool_name: str) -> Optional[Callable[..., Any]]:
        entry = self.tools.get(domain_path, {}).get(tool_name)
        return None if entry is None else entry.get("_handler")

    def unified_handler(self, domain_path: str, tool_name: str) -> Optional[Callable[..., Any]]:
        entry = self.tools.get(domain_path, {}).get(tool_name)
        return None if entry is None else entry.get("_uhandler")

    def has_package(self, path: str) -> bool:
        """路径下有工具（可开的包）。"""
        return bool(self.tools.get(path))

    def available_domains(self) -> List[Dict[str, Any]]:
        """可开的包列表（不含根 ``/tools``）：有工具的包，以及作为父包的"分组包"。

        分组包自身不带工具，价值在于一条总述 + 打开后放出的子包索引。没有这一条的话，
        无工具的包会被"有工具"判据整个滤掉——父包不进目录，子包就找不到父，折叠层级
        无从谈起（目录渲染按路径前缀判父子，且父必须在目录里）。"""
        group_paths = {
            p.rsplit("/", 1)[0]
            for p in self.packages
            if p.count("/") > 1 and p.rsplit("/", 1)[0] in self.packages
        }
        domains: List[Dict[str, Any]] = []
        for path, info in self.packages.items():
            if path == "/tools":
                continue
            if bool(self.tools.get(path)) or path in group_paths:
                domains.append({"path": path, "name": info["name"], "description": info["description"]})
        return domains

    def catalog_json(self, *, include_root: bool = True, include_parameters: bool = False) -> Dict[str, Any]:
        """「工具包目录」JSON：每个有工具的包及其工具名/说明（可选参数）。"""
        packages: List[Dict[str, Any]] = []
        for path in sorted(self.tools.keys()):
            if not include_root and path == "/tools":
                continue
            info = self.packages.get(path, {"name": path, "description": ""})
            tools: List[Dict[str, Any]] = []
            for _tool_name, tool_def in self.tools.get(path, {}).items():
                fn = cast(Dict[str, Any], tool_def.get("function") or {})
                tool_item: Dict[str, Any] = {
                    "name": fn.get("name") or _tool_name,
                    "description": fn.get("description") or "",
                }
                if include_parameters:
                    tool_item["parameters"] = fn.get("parameters") or {}
                tools.append(tool_item)
            if not tools:
                continue     # 空包不暴露
            packages.append({
                "path": path,
                "name": info.get("name") or path,
                "description": info.get("description") or "",
                "tools": sorted(tools, key=lambda x: x.get("name", "")),
            })
        return {"root": "/tools", "packages": packages}

    def visible_tools(self, domains: List[str], capabilities: Set[str]) -> List[Dict[str, Any]]:
        """本步模型能看到的工具（litellm 格式，按域顺序、注册顺序，同名去重）。

        规则：按 ``domains``（根 + 已开包）逐域取工具；包级 ``requires`` 缺任一 → 整包跳过；
        工具级 ``requires`` 缺任一 → 跳过；``hidden_when`` 含任一 → 跳过（对当前产品层多余）。
        ``capabilities`` 是产品层此刻的能力标签集合（``Runner.available_capabilities``）。
        """
        out: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        for domain in domains:
            if any(tag not in capabilities for tag in self.package_requires.get(domain, [])):
                continue
            for tool_name, tool_def in self.tools.get(domain, {}).items():
                fn = cast(Dict[str, Any], tool_def.get("function") or {})
                name = str(fn.get("name") or tool_name)
                if name in seen:
                    continue
                if any(tag not in capabilities for tag in cast(List[str], tool_def.get("_requires") or [])):
                    continue
                if any(tag in capabilities for tag in cast(List[str], tool_def.get("_hidden_when") or [])):
                    continue
                seen.add(name)
                out.append({k: v for k, v in tool_def.items() if not k.startswith("_")})
        return out

    def opened_package_prompts(self, opened_packages: List[str]) -> str:
        """已开各包的系统提示片段拼接（只取有非空提示的包）。"""
        parts: List[str] = []
        for path in opened_packages or []:
            if not path or path == "/tools":
                continue
            prompt = self.package_prompts.get(path, "").strip()
            if prompt:
                parts.append(prompt)
        return "\n\n".join(parts) if parts else ""


#: 模块级默认注册表。``Runtime(registry=None)`` 与下面的模块级函数都用它。
DEFAULT_REGISTRY = ToolRegistry()

# 兼容名：三张表就是默认注册表里的那三个 dict（同一对象，产品层 ``.update()`` 直接生效）。
TOOL_REGISTRY: Dict[str, Dict[str, Dict[str, Any]]] = DEFAULT_REGISTRY.tools
DOMAIN_INFO: Dict[str, Dict[str, Any]] = DEFAULT_REGISTRY.packages
PACKAGE_SYSTEM_PROMPTS: Dict[str, str] = DEFAULT_REGISTRY.package_prompts


# ── 模块级函数：全部委托默认注册表（给"只用一份"的产品层省事）──────────────

def register_package(path: str, *, name: str, description: str, system_prompt: Optional[str] = None) -> None:
    DEFAULT_REGISTRY.register_package(path, name=name, description=description, system_prompt=system_prompt)


def register_tool(
    domain_path: str, tool_name: str, tool_def: Dict[str, Any],
    handler: Optional[Callable[..., Any]] = None, *,
    route: Optional[str] = None,
) -> None:
    DEFAULT_REGISTRY.register_tool(domain_path, tool_name, tool_def, handler, route=route)


def get_tools_for_domain(domain_path: str) -> List[Dict[str, Any]]:
    return DEFAULT_REGISTRY.tools_for_domain(domain_path)


def get_tool_handler(domain_path: str, tool_name: str) -> Optional[Callable[..., Any]]:
    return DEFAULT_REGISTRY.tool_handler(domain_path, tool_name)


def register_unified_handler(
    domain_path: str, tool_name: str, adapter: Callable[[Dict[str, Any], "ToolContext"], Any],
) -> None:
    DEFAULT_REGISTRY.register_unified_handler(domain_path, tool_name, adapter)


def get_unified_handler(domain_path: str, tool_name: str) -> Optional[Callable[..., Any]]:
    return DEFAULT_REGISTRY.unified_handler(domain_path, tool_name)


def get_available_domains() -> List[Dict[str, Any]]:
    return DEFAULT_REGISTRY.available_domains()


def get_tool_catalog_json(*, include_root: bool = True, include_parameters: bool = False) -> Dict[str, Any]:
    return DEFAULT_REGISTRY.catalog_json(include_root=include_root, include_parameters=include_parameters)


def get_opened_package_prompts(opened_packages: List[str]) -> str:
    return DEFAULT_REGISTRY.opened_package_prompts(opened_packages)

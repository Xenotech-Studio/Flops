"""framework 工具分发协议：**package gate → route(server-side | executor) → invoke**。

``dispatch_tool`` 是 ``execute_tool`` 的「薄壳」框架部分：它只依赖注册表协议
（TOOL_REGISTRY / get_tool_handler / get_unified_handler / kwargs_adapter /
DOMAIN_INFO）+ 注入的 ``ToolRouter`` + 已构造好的 ``ToolContext``。**不含任何
产品业务**——工具名兼容、tool_domains 解析、redis 注入、ctx 构造等前置全部在
产品层的 ``execute_tool`` 里完成后再调用本函数。执行端路由的全部实现细节藏在
注入的 router.dispatch_to_executor 背后，framework 不感知。
"""
from __future__ import annotations

import logging
import traceback
from typing import Any, Dict, Optional

from .registry import (
    DEFAULT_REGISTRY,
    ToolContext,
    ToolRouter,
    kwargs_adapter,
)

logger = logging.getLogger("flops_agent.tools.dispatch")


async def dispatch_tool(
    tool_call: Any, arguments: Dict[str, Any], ctx: ToolContext, *,
    router: Optional[ToolRouter] = None,
) -> Any:
    """package gate → route → invoke。

    - 注册表说这个工具登记为送执行端（``register_tool(route=ROUTE_EXECUTOR)``），或 router 的追加判定
      说是：整体委托 ``router.dispatch_to_executor``（必然 return，不落注册表）。
    - 否则：在 ctx.tool_domains（本轮已打开的包）内解析工具，走统一 ``(arguments, ctx)`` 分发。
    - 登记为送执行端却没有注入 router：返回错误，不会误落本地 handler。
    """
    function_name = ctx.function_name
    tool_domains = ctx.tool_domains
    reg = ctx.registry or DEFAULT_REGISTRY

    # 分流归框架：注册表的路由标注是第一判据；router 的 is_executor_routed 只是产品层的追加口。
    routed = reg.is_executor_routed(function_name)
    if not routed and router is not None:
        probe = getattr(router, "is_executor_routed", None)
        routed = bool(probe(function_name)) if probe is not None else False
    if routed:
        if router is None:
            return {
                "success": False,
                "error": f"工具 {function_name} 登记为在执行端上运行，但本进程没有配置执行端投递（ToolRouter）。",
            }
        return await router.dispatch_to_executor(tool_call, arguments, ctx)

    # 从注册表获取工具处理函数（仅在本轮已打开的 domains 内查找；未打开包则拒绝执行）
    handler = None
    domain_hint = None
    try:
        domain_candidates = [d for d in (tool_domains or []) if isinstance(d, str) and d.strip()]  # pyright: ignore[reportUnnecessaryIsInstance] —— ToolContext.tool_domains 类型是契约，构造方未必校验
    except Exception:
        domain_candidates = []

    # 「可分发」= 有原始 _handler 或统一 _uhandler（后者支持仅注册 adapter 的 unified-only 工具）。
    for d in domain_candidates:
        h = reg.tool_handler(d, function_name)
        uh = reg.unified_handler(d, function_name)
        if h is not None or uh is not None:
            handler = h
            domain_hint = d
            break

    if domain_hint is None:
        # 工具不在已打开包中：若注册表里有（_handler 或 _uhandler），提示先打开对应包；否则报未知工具
        required_domain = None
        for d, defs in reg.tools.items():
            if not isinstance(d, str) or not d.strip():  # pyright: ignore[reportUnnecessaryIsInstance] —— 防注册表被非常规写入
                continue
            if function_name in defs and (
                defs[function_name].get("_handler") is not None
                or defs[function_name].get("_uhandler") is not None
            ):
                required_domain = d
                break
        if required_domain and required_domain != "/tools":
            pkg_info = reg.packages.get(required_domain, {})
            pkg_name = pkg_info.get("name") or required_domain
            return {
                "success": False,
                "error": f"使用工具 {function_name} 前，请先调用 open_tool_packages 打开对应工具包。",
                "required_package_path": required_domain,
                "required_package_name": pkg_name,
                "hint": f"先调用 open_tool_packages(package_paths=[\"{required_domain}\"]) 打开「{pkg_name}」后再重试。",
            }
        result = {
            "success": False,
            "error": f"未知的工具: {function_name} (tool_domains={tool_domains})",
        }
        logger.warning(f"工具执行失败: {function_name}, 错误: {result['error']}")
        return result

    # 调用工具处理函数
    try:
        # 统一调用协议：迁移过的工具挂了专用 _uhandler；其余用通用 kwargs_adapter 现场包装
        # 成 (arguments, ctx) 同一签名（含 stream_sink 按需注入）。
        _uhandler = reg.unified_handler(domain_hint, function_name)
        if _uhandler is None:
            if handler is None:
                # 理论不可达：domain_hint 命中的前提就是 handler 或 _uhandler 至少一个非空
                return {"success": False, "error": f"工具处理器丢失: {function_name}"}
            _uhandler = kwargs_adapter(handler)
        result = await _uhandler(arguments, ctx)
        logger.info(f"工具执行成功: {function_name}, 结果: {result}")
        return result
    except Exception as e:
        logger.error(f"工具执行出错: {function_name} (domain_hint={domain_hint}), 错误: {e}")
        traceback.print_exc()
        return {
            "success": False,
            "error": f"工具执行出错: {str(e)}",
        }


__all__ = ["dispatch_tool"]

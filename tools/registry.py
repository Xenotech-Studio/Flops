"""
工具注册表 - 基于路径的工具导航系统

工具路径结构：
/tools - 根路径，显示导航工具
/tools/flowtask - FlowTask 工具包
/tools/general - 通用工具包（时间等）
/tools/astro - 天文工具包（月相等）
/tools/web_search - 网络搜索工具包
/tools/web_reading - 有目标阅读工具包
"""

# 工具包元信息（用于给 Agent 展示目录结构）
DOMAIN_INFO = {
    "/tools": {
        "name": "工具导航",
        "description": "工具包目录与包管理（例如列出/打开/关闭工具包）。",
    },
    "/tools/flowtask": {
        "name": "FlowTask工具包",
        "description": "FlowTask 是一款任务管理软件，提供任务查询、项目管理、任务关系分析等功能。包含获取任务列表、查询任务详情、分析任务树结构等工具。",
    },
    "/tools/general": {
        "name": "通用工具包",
        "description": "包含时间查询、天气查询、农历（阴历）日历等通用工具。天气覆盖 Open-Meteo 全能力；农历支持公历与农历互转、春节/端午/中秋等节日的公历日期（需 zhdate）。",
    },
    "/tools/astro": {
        "name": "天文工具包",
        "description": "包含月相等天文相关工具。",
    },
    "/tools/web_search": {
        "name": "网络搜索工具包",
        "description": "提供网络搜索：单条/并行多查询，返回结构化结果列表（title/url/desc）。",
    },
    "/tools/web_reading": {
        "name": "有目标阅读工具包",
        "description": "对网页链接按阅读目标抓取并 LLM 概括。默认 HTTP 爬虫（不依赖本地浏览器），可选浏览器自动化。",
    },
}

# 工具注册表结构
# 每个工具包含：
# - domain_path: 工具所在的路径（如 "/tools/flowtask"）
# - tool_def: litellm 工具定义
# - handler: 工具执行函数

TOOL_REGISTRY = {}

def register_tool(domain_path: str, tool_name: str, tool_def: dict, handler=None):
    """
    注册工具到注册表
    
    Args:
        domain_path: 工具所在的路径，如 "/tools/flowtask"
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

def get_tools_for_domain(domain_path: str):
    """
    获取指定路径下的所有工具（litellm 格式）
    
    Args:
        domain_path: 路径，如 "/tools" 或 "/tools/flowtask"
    
    Returns:
        list: litellm 工具定义列表
    """
    tools = []
    
    # 获取当前路径下的工具
    if domain_path in TOOL_REGISTRY:
        for tool_name, tool_def in TOOL_REGISTRY[domain_path].items():
            # 移除内部字段，只返回 litellm 需要的格式
            tool_litellm = {k: v for k, v in tool_def.items() if not k.startswith("_")}
            tools.append(tool_litellm)
    
    return tools

def get_tool_handler(domain_path: str, tool_name: str):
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

def get_available_domains():
    """
    获取所有可用的工具包（子路径）
    
    Returns:
        list: 可用工具包列表，每个元素包含 name, path, description
    """
    domains = []

    for path, info in DOMAIN_INFO.items():
        if path == "/tools":
            continue
        if path in TOOL_REGISTRY and TOOL_REGISTRY[path]:
            domains.append({
                "path": path,
                "name": info["name"],
                "description": info["description"]
            })
    
    return domains


def get_tool_catalog_json(*, include_root: bool = True, include_parameters: bool = False) -> dict:
    """
    导出「工具包目录结构」JSON，用于直接注入给 Agent。

    注意：这是对现有 TOOL_REGISTRY 的序列化视图，不要求工具包一定由 JSON 文件维护。

    Returns:
        dict: JSON 可序列化目录结构
    """
    packages = []
    domain_paths = sorted(TOOL_REGISTRY.keys())
    for path in domain_paths:
        if not include_root and path == "/tools":
            continue
        info = DOMAIN_INFO.get(path, {"name": path, "description": ""})
        tools = []
        for _tool_name, tool_def in TOOL_REGISTRY.get(path, {}).items():
            fn = (tool_def or {}).get("function") or {}
            tool_item = {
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


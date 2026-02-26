"""
工具注册表 - 基于路径的工具导航系统

工具路径结构：
/tools - 根路径，显示导航工具
/tools/flowtask - FlowTask 工具包
/tools/general - 通用工具包（时间等）
/tools/astro - 天文工具包（月相等）
/tools/search_engine - 搜索引擎 + 读页面工具包（search_engine 得链接列表，read_pages 取页面正文）
/tools/on_executor/basic - 执行端基础工具包（列目录、读文件、执行命令、探测运行方式）
/tools/on_executor/coding - 执行端编程工具包（Cursor Agent）
"""
from typing import List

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
    "/tools/search_engine": {
        "name": "搜索引擎与读页面工具包",
        "description": "search_engine：支持多条 queries 并行搜索；read_pages：传入 items 抓取并理解页面，建议带 goal 指明阅读重点。先 search_engine 得链接，再 read_pages 读选中页。",
    },
    "/tools/on_executor/basic": {
        "name": "执行端基础工具包",
        "description": "在已连接执行端上执行的基础能力：列目录、读文件、执行命令、探测项目运行方式。需有在线执行端且打开本包后可用。",
    },
    "/tools/on_executor/coding": {
        "name": "执行端编程工具包",
        "description": "在已连接执行端上运行 Cursor Agent，完成代码级/项目级任务。需执行端具备 executor.cursor.agent 且打开本包后可用。",
    },
}

# 各工具包的系统提示片段：打开该包时注入到 system。键为 path，与 DOMAIN_INFO 一致。
# 用于「按需注入」：具体工具的使用规范写在各包此处，不写在中央 system，避免过拟合。
PACKAGE_SYSTEM_PROMPTS = {
    "/tools/flowtask": "",
    "/tools/general": "",
    "/tools/astro": "",
    "/tools/search_engine": """## 搜索引擎与读页面工具包（已打开）
- search_engine：支持并行多查询——queries 为数组，可一次传多条搜索句（如 [\"角度1\", \"角度2\"]），并行执行后合并去重。多角度/多关键词时用一条调用传多条 queries，不要拆成多次单条调用。仅产出链接列表，不获取页面正文。搜索结果的 title、desc 只供参考，不能作为事实依据；要确定实情须对选中链接用 read_pages。可考虑用 read_pages 并行读全部结果，也不会多花很多时间。
- 搜索引擎三选一（search_mode 参数，不传默认 duckduckgo-http）：(1) duckduckgo-http（默认）——DuckDuckGo HTTP 抓取，结果更接近一手信息与官方文档，适合技术、文档、事实查证；(2) tencent-api——腾讯云联网搜索，稳定、摘要好、中文内容多，需要稳定或偏中文经验时可选；(3) baidu-playwright-headless——百度无头浏览器，已弃用，不要选用。
- read_pages：传入 items（数组，每项含 url）读取页面内容。建议带上 goal：说明要重点查找什么（如用户问题的要点），便于从页面中提取相关信息；不传则概括该页要点。需要某链接的正文时用本工具，不要再用 search_engine。
- 当用户问外部事实、产品能力、当前信息等时，先 search_engine 得链接（多角度时传多条 queries），再对选中链接用 read_pages 取正文（建议传 goal）；事实性结论必须基于 read_pages 的产出并注明来源，不得仅凭搜索结果中的 title/desc 作答。
- 永远不可以只调用 search_engine 就结束；搜到链接后必须做后续操作（如用 read_pages 读选中页），再基于阅读结果回答。""",
    "/tools/on_executor/basic": """## 执行端基础工具包（已打开）
- local_list_files、local_read_file、local_exec_command、local_detect_run_summary 均在当前默认/指定执行端上执行；多台在线且未绑定时须在调用中传 executor_id。
- 路径参数为相对 workspace_root 或绝对路径；不确定项目在何路径时可先用 local_list_files 在 workspace_root 下列一层再传。""",
    "/tools/on_executor/coding": """## 执行端编程工具包（已打开）
- local_cursor_agent 的 cwd 必须为相对 workspace_root 的路径（如 FlowSeries/Flops）；用户只说项目名时先用 local_list_files 在 workspace_root 下找实际子路径再传 cwd。
- 代码理解、架构分析、技术报告等优先交给 local_cursor_agent 在 prompt 中写明要求；只读分析类任务在 prompt 中要求 Cursor 只读不写。
- 执行完成后用户界面已展示 Cursor 输出，本 Agent 简短收尾即可，不要复述长篇。""",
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


def get_opened_package_prompts(opened_packages: List[str]) -> str:
    """
    根据当前已打开的工具包路径，拼接各包的系统提示片段（用于按需注入 system）。
    仅当某包在 PACKAGE_SYSTEM_PROMPTS 中有非空内容时才追加。
    """
    parts = []
    for path in opened_packages or []:
        if not path or path == "/tools":
            continue
        prompt = PACKAGE_SYSTEM_PROMPTS.get(path, "").strip()
        if prompt:
            parts.append(prompt)
    if not parts:
        return ""
    return "\n\n".join(parts)


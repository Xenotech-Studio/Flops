"""
工具注册表 - 基于路径的工具导航系统

工具路径结构：
/tools - 根路径，显示导航工具
/tools/flowtask - FlowTask 工具包
/tools/general - 通用工具包（时间、月相等）
/tools/search - 信息检索工具包（未来扩展）
"""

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
    
    # 定义工具包信息
    domain_info = {
        "/tools/flowtask": {
            "name": "FlowTask工具包",
            "description": "FlowTask 是一款任务管理软件，提供任务查询、项目管理、任务关系分析等功能。包含获取任务列表、查询任务详情、分析任务树结构等工具。"
        },
        "/tools/general": {
            "name": "通用工具包",
            "description": "包含时间查询、月相计算等通用工具。"
        },
        "/tools/search": {
            "name": "信息检索工具包",
            "description": "提供网络搜索、文档检索等信息检索功能（未来扩展）。"
        }
    }
    
    for path, info in domain_info.items():
        if path in TOOL_REGISTRY and TOOL_REGISTRY[path]:
            domains.append({
                "path": path,
                "name": info["name"],
                "description": info["description"]
            })
    
    return domains


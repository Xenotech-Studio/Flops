"""
导航工具实现
"""
import json
from redis import Redis
from tools.utils import truncate_tool_output

# 需要从 server.py 导入 redis_client_user，这里先定义，实际使用时从外部传入
redis_client_user = None

def set_redis_client(client):
    """设置 Redis 客户端（从 server.py 传入）"""
    global redis_client_user
    redis_client_user = client

async def list_tool_packages_handler(user_id: str, conversation_id: str):
    """
    列出所有可用的工具包
    
    Returns:
        dict: 包含可用工具包列表
    """
    from tools.registry import get_available_domains
    
    domains = get_available_domains()
    
    result = {
        "success": True,
        "packages": domains,
        "message": f"当前有 {len(domains)} 个工具包可用"
    }
    
    return truncate_tool_output(result)

async def enter_tool_package_handler(package_path: str, user_id: str, conversation_id: str):
    """
    进入某个工具包
    
    Args:
        package_path: 工具包路径，如 "/tools/flowtask"
        user_id: 用户ID
        conversation_id: 对话ID
    
    Returns:
        dict: 执行结果
    """
    from tools.registry import get_tools_for_domain
    
    # 验证路径格式
    if not package_path.startswith("/tools/"):
        return {
            "success": False,
            "error": f"无效的工具包路径: {package_path}。路径必须以 /tools/ 开头。"
        }
    
    # 检查工具包是否存在
    available_tools = get_tools_for_domain(package_path)
    if not available_tools:
        return {
            "success": False,
            "error": f"工具包 {package_path} 不存在或为空"
        }
    
    # 更新对话状态中的 current_domain
    key = f"conversation:{user_id}:{conversation_id}"
    if redis_client_user and redis_client_user.exists(key):
        conversation = json.loads(redis_client_user.get(key))
        conversation["current_domain"] = package_path
        redis_client_user.set(key, json.dumps(conversation))
    
    result = {
        "success": True,
        "domain": package_path,
        "available_tools": [tool["function"]["name"] for tool in available_tools],
        "message": f"已进入工具包 {package_path}，现在可以使用 {len(available_tools)} 个工具"
    }
    
    return truncate_tool_output(result)

async def exit_tool_package_handler(user_id: str, conversation_id: str):
    """
    退出当前工具包，返回到根路径 /tools
    
    Args:
        user_id: 用户ID
        conversation_id: 对话ID
    
    Returns:
        dict: 执行结果
    """
    # 更新对话状态中的 current_domain 为 /tools
    key = f"conversation:{user_id}:{conversation_id}"
    if redis_client_user and redis_client_user.exists(key):
        conversation = json.loads(redis_client_user.get(key))
        conversation["current_domain"] = "/tools"
        redis_client_user.set(key, json.dumps(conversation))
    
    result = {
        "success": True,
        "domain": "/tools",
        "message": "已退出工具包，返回到工具导航界面"
    }
    
    return truncate_tool_output(result)


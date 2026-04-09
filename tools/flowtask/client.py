"""
FlowTask HTTP 客户端
用于调用 FlowTaskServer 的 API
"""
import httpx
import logging
import os

logger = logging.getLogger(__name__)

# FlowTaskServer 的 base URL（从环境变量或配置读取）
# 优先级：环境变量 > config.py > 默认值
try:
    from config import FLOWTASK_SERVER_URL
except ImportError:
    FLOWTASK_SERVER_URL = os.getenv("FLOWTASK_SERVER_URL", "https://task.xenotech.studio")

async def get_tasks_from_flowtask(user_id: str, access_token: str, project_id: str = None):
    """
    从 FlowTaskServer 获取任务列表
    
    Args:
        user_id: 用户ID
        access_token: 访问令牌
        project_id: 项目ID（可选）
    
    Returns:
        list: 任务列表
    """
    async with httpx.AsyncClient() as client:
        params = {
            "user_id": user_id,
            "access_token": access_token
        }
        if project_id:
            params["project_id"] = project_id
        
        try:
            response = await client.get(
                f"{FLOWTASK_SERVER_URL}/api/tasks",
                params=params,
                timeout=10.0
            )
            response.raise_for_status()
            tasks = response.json()
            logger.info(f"从 FlowTaskServer 获取到 {len(tasks)} 个任务")
            return tasks
        except httpx.HTTPError as e:
            logger.error(f"调用 FlowTaskServer API 失败: {e}")
            raise Exception(f"无法连接到 FlowTaskServer: {str(e)}")

async def get_projects_from_flowtask(
    user_id: str, access_token: str, *, include_archived: bool = False
):
    """
    从 FlowTaskServer 获取项目列表
    
    Args:
        user_id: 用户ID
        access_token: 访问令牌
        include_archived: 为 True 时包含已归档项目（传 include_archived=1）
    
    Returns:
        list: 项目列表
    """
    async with httpx.AsyncClient() as client:
        params = {
            "user_id": user_id,
            "access_token": access_token,
        }
        if include_archived:
            params["include_archived"] = "1"

        try:
            response = await client.get(
                f"{FLOWTASK_SERVER_URL}/api/projects",
                params=params,
                timeout=10.0
            )
            response.raise_for_status()
            projects = response.json()
            logger.info(f"从 FlowTaskServer 获取到 {len(projects)} 个项目")
            return projects
        except httpx.HTTPError as e:
            logger.error(f"调用 FlowTaskServer API 失败: {e}")
            raise Exception(f"无法连接到 FlowTaskServer: {str(e)}")


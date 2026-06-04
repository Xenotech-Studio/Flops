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
    FLOWTASK_SERVER_URL = os.getenv("FLOWTASK_SERVER_URL", "http://127.0.0.1:9999")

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
    async with httpx.AsyncClient(trust_env=False) as client:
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
    async with httpx.AsyncClient(trust_env=False) as client:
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


async def get_project_from_flowtask(project_id: str):
    """
    从 FlowTaskServer 获取单个项目（GET /api/projects/{project_id}）。
    由 Flops 在验证用户归属后再调用；FlowTask 侧该接口本身不校验 access_token。
    """
    pid = str(project_id or "").strip()
    if not pid:
        raise ValueError("project_id 不能为空")

    async with httpx.AsyncClient(trust_env=False) as client:
        try:
            response = await client.get(
                f"{FLOWTASK_SERVER_URL}/api/projects/{pid}",
                timeout=10.0,
            )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise Exception(f"FlowTaskServer 返回格式异常: {data!r}")
            return data
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = e.response.text
            except Exception:
                detail = ""
            logger.error(
                f"FlowTaskServer 获取项目失败: status={e.response.status_code} detail={detail}"
            )
            if e.response.status_code == 404:
                raise Exception("项目不存在")
            raise Exception(
                f"FlowTaskServer 获取项目失败 (HTTP {e.response.status_code}): {detail}"
            )
        except httpx.HTTPError as e:
            logger.error(f"调用 FlowTaskServer API 失败: {e}")
            raise Exception(f"无法连接到 FlowTaskServer: {str(e)}")


async def create_project_in_flowtask(
    user_id: str,
    access_token: str,
    *,
    project_id: str,
    name: str,
    description: str = "",
):
    """
    在 FlowTaskServer 创建项目（POST /api/project upsert）。

    FlowTaskServer 约定 project id 由客户端生成；本函数要求调用方传入新生成的 UUID/字符串 id。
    会把 owner（user_id）写入 users，FlowTask 端会把项目加入 user_projects:{uid} 集合。

    Args:
        user_id: 项目 owner 的用户 ID（必须已存在于用户系统）
        access_token: 调用方的访问令牌（仅用于日志/未来鉴权；当前 FlowTask 的 POST 接口未校验）
        project_id: 客户端生成的项目 ID，需在 FlowTask 全局唯一
        name: 项目名（必填）
        description: 项目描述（可选）

    Returns:
        dict: FlowTaskServer 返回的 project（"project" 字段下的对象）

    Raises:
        Exception: 网络/HTTP/语义错误统一抛 Exception，由上层翻译成 HTTP 响应
    """
    if not project_id or not str(project_id).strip():
        raise ValueError("project_id 不能为空")
    if not name or not str(name).strip():
        raise ValueError("项目名不能为空")

    body = {
        "id": str(project_id).strip(),
        "name": str(name).strip(),
        "description": str(description or "").strip(),
        # FlowTask 收到 users 时会同步维护 user_projects:{uid} 集合
        "users": [user_id],
    }

    async with httpx.AsyncClient(trust_env=False) as client:
        try:
            response = await client.post(
                f"{FLOWTASK_SERVER_URL}/api/project",
                json=body,
                timeout=10.0,
            )
            response.raise_for_status()
            data = response.json() or {}
            project = data.get("project") if isinstance(data, dict) else None
            if not isinstance(project, dict):
                raise Exception(f"FlowTaskServer 返回格式异常: {data!r}")
            logger.info(
                f"在 FlowTaskServer 创建项目成功: id={project.get('id')} name={project.get('name')}"
            )
            return project
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = e.response.text
            except Exception:
                detail = ""
            logger.error(
                f"调用 FlowTaskServer 创建项目失败: status={e.response.status_code} detail={detail}"
            )
            raise Exception(
                f"FlowTaskServer 创建项目失败 (HTTP {e.response.status_code}): {detail}"
            )
        except httpx.HTTPError as e:
            logger.error(f"调用 FlowTaskServer API 失败: {e}")
            raise Exception(f"无法连接到 FlowTaskServer: {str(e)}")


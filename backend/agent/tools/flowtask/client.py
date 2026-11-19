"""
FlowTask HTTP 客户端
用于调用 FlowTaskServer 的 API
"""
import httpx
from infra.device_attribution import origin_headers
import logging
import os
from typing import Any, Dict, List, Optional, cast
from urllib.parse import quote

logger = logging.getLogger(__name__)

# FlowTaskServer 的 base URL（从环境变量或配置读取）
# 优先级：环境变量 > config.py > 默认值
try:
    import config as _config
    FLOWTASK_SERVER_URL = getattr(
        _config, "FLOWTASK_SERVER_URL", os.getenv("FLOWTASK_SERVER_URL", "http://127.0.0.1:9999")
    )
except ImportError:
    # 与 try 分支同名重赋值：二选一的模块加载期一次性初始化，非运行时可变状态
    FLOWTASK_SERVER_URL = os.getenv("FLOWTASK_SERVER_URL", "http://127.0.0.1:9999")  # pyright: ignore[reportConstantRedefinition]


def _origin_headers_from(origin: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """把 caller 抓到的 X-Origin-* 透传头打包，便于上游把 WS 广播 origin 还原。
    origin 可来自 Flops 请求头（X-Client-Instance-Id / Authorization 等转译），nil 时返回空 dict。"""
    if not isinstance(origin, dict):
        return {}
    out: Dict[str, str] = {}
    for k, v in origin.items():
        if not isinstance(k, str):  # pyright: ignore[reportUnnecessaryIsInstance] —— 标注为 Dict[str, Any]，但 origin 来自调用方动态转译的请求头，防御性保留
            continue
        if not (k.lower().startswith("x-origin-") or k.lower() in {
            "x-client-instance-id", "authorization", "x-flops-time-zone",
        }):
            continue
        if v is None:
            continue
        sv = str(v).strip()
        if sv:
            out[k] = sv
    return out


def _headers_with_bearer(access_token: Optional[str] = None) -> Dict[str, str]:
    """Use an authenticated identity for viewer-local upstream responses."""
    headers = dict(origin_headers())
    token = str(access_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


async def get_tasks_from_flowtask(
    user_id: str,
    access_token: str,
    project_id: Optional[str] = None,
    *,
    task_id: Optional[str] = None,
    include_archived: bool = False,
) -> List[Dict[str, Any]]:
    """
    从 FlowTaskServer 获取任务列表

    Args:
        user_id: 用户ID
        access_token: 访问令牌
        project_id: 项目ID（可选）
        task_id: 仅获取该任务（可选；命中时返回长度为 0/1 的列表）
        include_archived: 为 True 时包含已归档项目内任务

    Returns:
        list: 任务列表
    """
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        params = {
            "user_id": user_id,
            "access_token": access_token,
        }
        if project_id:
            params["project_id"] = project_id
        if task_id:
            params["task_id"] = task_id
        if include_archived:
            params["include_archived"] = "1"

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


async def get_task_by_id_from_flowtask(
    task_id: str, *, access_token: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    仅按 task_id 查单任务（GET /api/tasks?task_id=...）。
    Deliberately omits the ``user_id`` query filter because it can hide a
    collaborator task whose ``users`` list does not include the project owner.
    A Bearer header is still forwarded when available so the upstream renders
    timestamps in that identity's persisted IANA timezone.
    """
    tid = str(task_id or "").strip()
    if not tid:
        raise ValueError("task_id 不能为空")
    async with httpx.AsyncClient(trust_env=False, headers=_headers_with_bearer(access_token)) as client:
        try:
            response = await client.get(
                f"{FLOWTASK_SERVER_URL}/api/tasks",
                params={"task_id": tid, "include_archived": "1"},
                timeout=10.0,
            )
            response.raise_for_status()
            raw: Any = response.json()
            # 上游对 task_id 查询正常返回 list[task]；这里对返回结构做防御：
            # 兼容 list / 单个 task dict / {"tasks":[...]} 三种形态，避免结构变动时静默丢任务。
            items: Any = raw
            if isinstance(raw, dict):
                raw_dict = cast(Dict[str, Any], raw)
                tasks_val = raw_dict.get("tasks")
                if isinstance(tasks_val, list):
                    items = cast(List[Any], tasks_val)
                elif raw_dict.get("id"):
                    return raw_dict
                else:
                    return None
            if isinstance(items, list) and items:
                items_list = cast(List[Any], items)
                first = items_list[0]
                if isinstance(first, dict):
                    return cast(Dict[str, Any], first)
            return None
        except httpx.HTTPError as e:
            logger.error(f"调用 FlowTaskServer GET /api/tasks 失败: {e}")
            raise Exception(f"无法连接到 FlowTaskServer: {str(e)}")


async def add_task_in_flowtask(task: Dict[str, Any], *, origin: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    在 FlowTaskServer 新建任务（POST /api/add_task）。
    上游零鉴权，调用方需在 Flops 路由层完成项目归属校验并补好 users/creator。
    origin: 由上层从 Flops 请求头抽取的 Authorization/X-Client-Instance-Id 等，转传给上游
    用于 WS 广播 origin 字段（origin_user_id/origin_device_name/origin_token_hash/origin_client_instance_id）。
    """
    if not isinstance(task, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注为 Dict[str, Any]，但本函数供 agent 工具层动态传参，运行期可能违反标注
        raise ValueError("task 必须为 dict")
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        try:
            response = await client.post(
                f"{FLOWTASK_SERVER_URL}/api/add_task",
                json=task,
                headers=_origin_headers_from(origin),
                timeout=10.0,
            )
            response.raise_for_status()
            raw: Any = response.json() or {}
            if not isinstance(raw, dict):
                raise Exception(f"FlowTaskServer 返回格式异常: {raw!r}")
            return cast(Dict[str, Any], raw)
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = e.response.text
            except Exception:
                detail = ""
            logger.error(
                f"调用 FlowTaskServer add_task 失败: status={e.response.status_code} detail={detail}"
            )
            raise Exception(
                f"FlowTaskServer add_task 失败 (HTTP {e.response.status_code}): {detail}"
            )
        except httpx.HTTPError as e:
            logger.error(f"调用 FlowTaskServer API 失败: {e}")
            raise Exception(f"无法连接到 FlowTaskServer: {str(e)}")


async def update_task_in_flowtask(task_patch: Dict[str, Any], *, origin: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    更新任务（POST /api/update_tasks）。
    注意：上游虽以 dict.update 合并入旧 task，但语义上 task_patch 仍按整体覆盖处理；
    它会把传入的所有字段写到 task 上（除了上游强制忽略的 lastedited* 等时间戳）。
    调用方须保证已做归属校验和 users/creator 约束。
    """
    if not isinstance(task_patch, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注为 Dict[str, Any]，但本函数供 agent 工具层动态传参，运行期可能违反标注
        raise ValueError("task_patch 必须为 dict")
    if not str(task_patch.get("id") or "").strip():
        raise ValueError("task_patch.id 必填")
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        try:
            response = await client.post(
                f"{FLOWTASK_SERVER_URL}/api/update_tasks",
                json=task_patch,
                headers=_origin_headers_from(origin),
                timeout=10.0,
            )
            response.raise_for_status()
            raw: Any = response.json() or {}
            if not isinstance(raw, dict):
                raise Exception(f"FlowTaskServer 返回格式异常: {raw!r}")
            return cast(Dict[str, Any], raw)
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = e.response.text
            except Exception:
                detail = ""
            logger.error(
                f"调用 FlowTaskServer update_tasks 失败: status={e.response.status_code} detail={detail}"
            )
            raise Exception(
                f"FlowTaskServer update_tasks 失败 (HTTP {e.response.status_code}): {detail}"
            )
        except httpx.HTTPError as e:
            logger.error(f"调用 FlowTaskServer API 失败: {e}")
            raise Exception(f"无法连接到 FlowTaskServer: {str(e)}")


async def delete_task_in_flowtask(task_id: str, *, origin: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """软删除任务（POST /api/delete_task）。"""
    tid = str(task_id or "").strip()
    if not tid:
        raise ValueError("task_id 不能为空")
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        try:
            response = await client.post(
                f"{FLOWTASK_SERVER_URL}/api/delete_task",
                json={"task_id": tid},
                headers=_origin_headers_from(origin),
                timeout=10.0,
            )
            response.raise_for_status()
            raw: Any = response.json() or {}
            if not isinstance(raw, dict):
                raise Exception(f"FlowTaskServer 返回格式异常: {raw!r}")
            return cast(Dict[str, Any], raw)
        except httpx.HTTPStatusError as e:
            logger.error(
                "FlowTaskServer delete_task failed: task_id=%s status=%s",
                tid, e.response.status_code,
            )
            raise
        except httpx.HTTPError as e:
            logger.error(
                "FlowTaskServer delete_task transport failed: task_id=%s error=%s",
                tid, type(e).__name__,
            )
            raise


async def move_task_to_project_in_flowtask(
    task_id: str,
    target_project_id: str,
    *,
    global_position: Optional[Dict[str, Any]] = None,
    origin: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """跨项目移动任务子树（POST /api/move_task_to_project）。"""
    tid = str(task_id or "").strip()
    tpid = str(target_project_id or "").strip()
    if not tid:
        raise ValueError("task_id 不能为空")
    if not tpid:
        raise ValueError("target_project_id 不能为空")
    body: Dict[str, Any] = {"task_id": tid, "target_project_id": tpid}
    if isinstance(global_position, dict):
        body["global_position"] = global_position
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        try:
            response = await client.post(
                f"{FLOWTASK_SERVER_URL}/api/move_task_to_project",
                json=body,
                headers=_origin_headers_from(origin),
                timeout=15.0,
            )
            response.raise_for_status()
            raw: Any = response.json() or {}
            if not isinstance(raw, dict):
                raise Exception(f"FlowTaskServer 返回格式异常: {raw!r}")
            return cast(Dict[str, Any], raw)
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = e.response.text
            except Exception:
                detail = ""
            logger.error(
                f"调用 FlowTaskServer move_task_to_project 失败: status={e.response.status_code} detail={detail}"
            )
            raise Exception(
                f"FlowTaskServer move_task_to_project 失败 (HTTP {e.response.status_code}): {detail}"
            )
        except httpx.HTTPError as e:
            logger.error(f"调用 FlowTaskServer API 失败: {e}")
            raise Exception(f"无法连接到 FlowTaskServer: {str(e)}")


async def allocate_task_ids_from_flowtask(count: int = 1) -> List[str]:
    """从 FlowTaskServer 预分配若干 UUID v4 任务 ID（GET /api/allocate_task_ids?count=N），1–50。"""
    n = int(count or 1)
    if n < 1:
        n = 1
    if n > 50:
        n = 50
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        try:
            response = await client.get(
                f"{FLOWTASK_SERVER_URL}/api/allocate_task_ids",
                params={"count": n},
                timeout=10.0,
            )
            response.raise_for_status()
            raw: Any = response.json() or {}
            ids: Any = None
            if isinstance(raw, dict):
                raw_dict = cast(Dict[str, Any], raw)
                ids = raw_dict.get("ids")
            if not isinstance(ids, list):
                raise Exception(f"FlowTaskServer 返回格式异常: {raw!r}")
            ids_list = cast(List[Any], ids)
            return [str(x) for x in ids_list if x]
        except httpx.HTTPError as e:
            logger.error(f"调用 FlowTaskServer allocate_task_ids 失败: {e}")
            raise Exception(f"无法连接到 FlowTaskServer: {str(e)}")

async def get_projects_from_flowtask(
    user_id: str, access_token: str, *, include_archived: bool = False
) -> List[Dict[str, Any]]:
    """
    从 FlowTaskServer 获取项目列表
    
    Args:
        user_id: 用户ID
        access_token: 访问令牌
        include_archived: 为 True 时包含已归档项目（传 include_archived=1）
    
    Returns:
        list: 项目列表
    """
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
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


async def get_project_from_flowtask(
    project_id: str, *, access_token: Optional[str] = None,
) -> Dict[str, Any]:
    """
    从 FlowTaskServer 获取单个项目（GET /api/projects/{project_id}）。
    Flops verifies project access before calling.  The optional Bearer header
    is for identity-scoped timezone rendering, not for a process-global view.
    """
    pid = str(project_id or "").strip()
    if not pid:
        raise ValueError("project_id 不能为空")

    async with httpx.AsyncClient(trust_env=False, headers=_headers_with_bearer(access_token)) as client:
        try:
            response = await client.get(
                f"{FLOWTASK_SERVER_URL}/api/projects/{pid}",
                timeout=10.0,
            )
            response.raise_for_status()
            raw: Any = response.json()
            if not isinstance(raw, dict):
                raise Exception(f"FlowTaskServer 返回格式异常: {raw!r}")
            return cast(Dict[str, Any], raw)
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
    fields: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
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
        fields: 调用方传入的完整 project 对象；作为请求 body 基底原样透传给上游
                （default_handler / *acceptance* / 归档标记等初始设置得以保留），
                仅 id / name / users 由本函数强制钉死，避免越权/漂移。

    Returns:
        dict: FlowTaskServer 返回的 project（"project" 字段下的对象）

    Raises:
        Exception: 网络/HTTP/语义错误统一抛 Exception，由上层翻译成 HTTP 响应
    """
    if not project_id or not str(project_id).strip():
        raise ValueError("project_id 不能为空")
    if not name or not str(name).strip():
        raise ValueError("项目名不能为空")

    # 以调用方的完整 body 为基底透传，再钉死 id/name/users（description 显式给了就以它为准）。
    body: Dict[str, Any] = dict(fields) if isinstance(fields, dict) else {}
    body["id"] = str(project_id).strip()
    body["name"] = str(name).strip()
    if description is not None and str(description).strip():  # pyright: ignore[reportUnnecessaryComparison] —— description 标注为 str，但本函数供 agent 工具层动态传参，运行期可能传入 None
        body["description"] = str(description).strip()
    else:
        body.setdefault("description", "")
    # FlowTask 收到 users 时会同步维护 user_projects:{uid} 集合
    body["users"] = [user_id]

    async with httpx.AsyncClient(trust_env=False, headers=_headers_with_bearer(access_token)) as client:
        try:
            response = await client.post(
                f"{FLOWTASK_SERVER_URL}/api/project",
                json=body,
                timeout=10.0,
            )
            response.raise_for_status()
            raw: Any = response.json() or {}
            project: Any = None
            if isinstance(raw, dict):
                raw_dict = cast(Dict[str, Any], raw)
                project = raw_dict.get("project")
            if not isinstance(project, dict):
                raise Exception(f"FlowTaskServer 返回格式异常: {raw!r}")
            project = cast(Dict[str, Any], project)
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


async def update_project_in_flowtask(
    project_body: Dict[str, Any], *, access_token: Optional[str] = None,
) -> Dict[str, Any]:
    """
    更新项目（POST /api/project upsert，整对象透传）。

    与 create 同一上游端点；调用方（网关）负责先校验用户对该项目的可见性/归属，
    并把 id 钉死为目标项目，避免越权改动他人项目。

    Returns:
        dict: FlowTaskServer 返回的 project（"project" 字段下的对象），无则返回原 body
    """
    if not isinstance(project_body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注为 Dict[str, Any]，但本函数供 agent 工具层动态传参，运行期可能违反标注
        raise ValueError("project_body 必须为对象")
    pid = str(project_body.get("id") or "").strip()
    if not pid:
        raise ValueError("id 不能为空")

    async with httpx.AsyncClient(trust_env=False, headers=_headers_with_bearer(access_token)) as client:
        try:
            response = await client.post(
                f"{FLOWTASK_SERVER_URL}/api/project",
                json=project_body,
                timeout=10.0,
            )
            response.raise_for_status()
            raw: Any = response.json() or {}
            project: Any = None
            if isinstance(raw, dict):
                raw_dict = cast(Dict[str, Any], raw)
                project = raw_dict.get("project")
            if isinstance(project, dict):
                return cast(Dict[str, Any], project)
            return dict(project_body)
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = e.response.text
            except Exception:
                detail = ""
            logger.error(
                f"调用 FlowTaskServer 更新项目失败: status={e.response.status_code} detail={detail}"
            )
            raise Exception(
                f"FlowTaskServer 更新项目失败 (HTTP {e.response.status_code}): {detail}"
            )
        except httpx.HTTPError as e:
            logger.error(f"调用 FlowTaskServer API 失败: {e}")
            raise Exception(f"无法连接到 FlowTaskServer: {str(e)}")


async def delete_project_in_flowtask(
    project_id: str, *, access_token: Optional[str] = None,
) -> Dict[str, Any]:
    """删除项目及其关联任务（POST /api/delete_project）。"""
    pid = str(project_id or "").strip()
    if not pid:
        raise ValueError("project_id 不能为空")
    async with httpx.AsyncClient(trust_env=False, headers=_headers_with_bearer(access_token)) as client:
        try:
            response = await client.post(
                f"{FLOWTASK_SERVER_URL}/api/delete_project",
                json={"id": pid},
                timeout=10.0,
            )
            response.raise_for_status()
            raw: Any = response.json() or {}
            if isinstance(raw, dict):
                return cast(Dict[str, Any], raw)
            return {"ok": True}
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = e.response.text
            except Exception:
                detail = ""
            logger.error(
                f"调用 FlowTaskServer 删除项目失败: status={e.response.status_code} detail={detail}"
            )
            raise Exception(
                f"FlowTaskServer 删除项目失败 (HTTP {e.response.status_code}): {detail}"
            )
        except httpx.HTTPError as e:
            logger.error(f"调用 FlowTaskServer API 失败: {e}")
            raise Exception(f"无法连接到 FlowTaskServer: {str(e)}")



async def get_task_events_from_flowtask(
    user_id: str, access_token: str, scope: str, entity_id: str,
    *, limit: int = 50, cursor: Optional[str] = None,
) -> Dict[str, Any]:
    """Phase 1 event queries; propagate auth and upstream error status to the gateway."""
    if scope not in {"tasks", "projects"}:
        raise ValueError("Invalid history scope")
    params: Dict[str, Any] = {"user_id": user_id, "access_token": access_token, "limit": limit}
    if cursor:
        params["cursor"] = cursor
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        response = await client.get(
            f"{FLOWTASK_SERVER_URL}/api/{scope}/{quote(entity_id, safe='')}/events",
            params=params, timeout=15.0,
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("Invalid history response")
        return cast(Dict[str, Any], result)

"""
FlowTask integration helpers shared between server.py and routers/flowtask.py.
"""
import logging
from typing import Optional, Any, Set

from fastapi import HTTPException

from subsystems.auth_system.access_token import get_user_access_token
from agent.tool_system.flowtask.client import get_projects_from_flowtask


async def _fetch_user_flowtask_project_id_set(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用：server.py / tools/flowtask/tools.py 导入
    user_id: str, *, include_archived: bool = True
) -> Optional[Set[str]]:
    """
    透传 FlowTask 拉当前用户的项目 id 集合（含归档），用于校验"会话归属是否合法"。
    用户没有 access_token 或 FlowTask 不可达时返回 None（调用方自行决定 403 / 跳过校验）。
    """
    token = get_user_access_token(user_id)
    if not token:
        return None
    try:
        projects = await get_projects_from_flowtask(
            user_id, token, include_archived=include_archived
        )
    except Exception as e:
        logging.getLogger(__name__).warning(
            "fetch flowtask project set failed (uid=%s): %s", user_id, e
        )
        return None
    out: Set[str] = set()
    if isinstance(projects, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：HTTP 边界返回值
        for p in projects:
            if not isinstance(p, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：HTTP 边界返回值
                continue
            pid = str(p.get("id") or "").strip()
            if pid:
                out.add(pid)
    return out


def _normalize_optional_flowtask_project_id_for_assignment(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用：server.py 导入
    user_id: str, raw: Any
) -> Optional[str]:
    """
    解析 body 里的 flowtask_project_id：
      - None / 缺失：返回 None 表示「不分配」；
      - 字符串：strip 后非空则返回（含个人项目 {uid}_personal）；
      - 空串：视为「显式不分配」，返回空串 "" 由 caller 区分。
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise HTTPException(status_code=400, detail="flowtask_project_id must be string or null")
    s = raw.strip()
    if not s:
        return ""
    return s

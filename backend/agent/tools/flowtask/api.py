"""
FlowTask integration routes.

GET    /api/flowtask/projects
GET    /api/flowtask/projects/{project_id}
POST   /api/flowtask/projects
POST   /api/flowtask/projects/{project_id}
DELETE /api/flowtask/projects/{project_id}
POST   /api/conversations/{conversation_id}/flowtask_project
GET    /api/flowtask/projects/{project_id}/folders
POST   /api/flowtask/projects/{project_id}/folders
POST   /api/flowtask/projects/{project_id}/folders/reorder
PATCH  /api/flowtask/folders/{folder_id}
DELETE /api/flowtask/folders/{folder_id}
POST   /api/conversations/{conversation_id}/placement
GET    /api/flowtask/tasks
POST   /api/flowtask/add_task
POST   /api/flowtask/update_tasks
POST   /api/flowtask/delete_task
POST   /api/flowtask/move_task_to_project
GET    /api/flowtask/allocate_task_ids
WS     /api/flowtask/ws/project/{project_id}
"""
import asyncio
import httpx
from infra.device_attribution import origin_headers
import json
import logging
import uuid
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, cast
from urllib.parse import unquote, urlencode

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)

from infra import redis_clients
from infra.time_policy import utc_iso
from subsystems.auth_system.current_user import get_current_user_id, ws_access_token
from subsystems.inbox_system import emitters
from subsystems.auth_system.access_token import get_user_access_token
from agent.tools.flowtask.client import (
    FLOWTASK_SERVER_URL,
    add_task_in_flowtask,
    allocate_task_ids_from_flowtask,
    create_project_in_flowtask,
    delete_project_in_flowtask,
    delete_task_in_flowtask,
    get_project_from_flowtask,
    update_project_in_flowtask,
    get_projects_from_flowtask,
    get_tasks_from_flowtask,
    get_task_events_from_flowtask,
    move_task_to_project_in_flowtask,
    update_task_in_flowtask,
)
from agent.tools.flowtask.tools import (
    build_task_tree_lines,
    _descendants_set_via_children_id,  # pyright: ignore[reportPrivateUsage]
)
from subsystems.user_system import get_user_id_from_token
from agent.conversation_system.store import (
    add_conversation_to_flowtask_folder,
    add_conversation_to_flowtask_project,
    count_conversations_in_flowtask_folder,
    count_conversations_in_flowtask_project,
    flowtask_project_conversations_key,
    list_conversation_ids_in_flowtask_folder,
    load_flowtask_folder,
    remove_conversation_from_flowtask_folder,
    remove_conversation_from_flowtask_project,
    save_flowtask_folder,
    list_flowtask_folder_ids_for_project,
    list_flowtask_folders_for_project,
    delete_flowtask_folder,
)

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

router = APIRouter()


def _redis() -> "SyncRedisLike":
    r = redis_clients.redis_client_user
    if r is None:
        raise HTTPException(status_code=503, detail="Redis not ready")
    return r


async def _notify_sidebar_refresh(
    user_id: str,
    reason: str = "structure",
    origin_client_instance_id: Optional[str] = None,
) -> None:
    """触发同用户全部侧栏长连发出 sidebar_refresh，让其他标签页 silent-refresh 列表。
    server.py 启动时把真正的 SSE 推送函数注入 emitters.inbox_sidebar_refresh_emitter；
    没注入时静默 no-op。origin_client_instance_id 用于让发起标签自己 skip 自回显。"""
    emit = emitters.inbox_sidebar_refresh_emitter
    if emit is None:
        return
    try:
        await emit(user_id, reason, origin_client_instance_id)
    except Exception:
        logging.getLogger(__name__).warning(
            "sidebar_refresh emit failed: uid=%s reason=%s", user_id, reason
        )


_SCARD_CHUNK_SIZE = 500


def _count_conversations_for_projects(
    r: Any, user_id: str, project_ids: List[str]
) -> Dict[str, int]:
    """批量读取多个项目的会话数（SCARD）；N>=2 时按批走 pipeline(transaction=False) 把 N 次 RTT 合并为 1 次，
    duck-typed Redis 无 pipeline 或单批异常时回退逐键 count_conversations_in_flowtask_project 保留容错语义。"""
    if r is None or not user_id or not project_ids:
        return {}
    unique_pids = list(dict.fromkeys(pid for pid in project_ids if pid))
    if not unique_pids:
        return {}
    if len(unique_pids) == 1:
        pid = unique_pids[0]
        return {pid: count_conversations_in_flowtask_project(r, user_id, pid)}
    pipeline_fn = getattr(r, "pipeline", None)
    use_pipeline = callable(pipeline_fn)
    counts: Dict[str, int] = {}
    for start in range(0, len(unique_pids), _SCARD_CHUNK_SIZE):
        chunk = unique_pids[start : start + _SCARD_CHUNK_SIZE]
        if use_pipeline:
            try:
                pipe = pipeline_fn(transaction=False)
                for pid in chunk:
                    pipe.scard(flowtask_project_conversations_key(user_id, pid))
                raw_results = pipe.execute()
                if isinstance(raw_results, (list, tuple)) and len(raw_results) == len(chunk):
                    for pid, val in zip(chunk, raw_results):
                        try:
                            counts[pid] = int(val or 0)
                        except Exception:
                            counts[pid] = 0
                    continue
            except Exception:
                pass
        for pid in chunk:
            counts[pid] = count_conversations_in_flowtask_project(r, user_id, pid)
    return counts


def _augment_projects_with_conversation_counts(
    r: Any, user_id: str, projects: Any
) -> List[Dict[str, Any]]:
    """原样透传上游 project 全字段，并批量附加 Flops 侧 conversation_count。"""
    valid_projects: List[Dict[str, Any]] = [
        p
        for p in (projects if isinstance(projects, list) else [])  # pyright: ignore[reportUnnecessaryIsInstance] —— 声明类型是契约，上游 FlowTaskServer HTTP 响应未必真的是 list，运行时防御
        if isinstance(p, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 同上，元素形状不受声明类型保证
    ]
    if not valid_projects:
        return []
    pids = [str(p.get("id") or "").strip() for p in valid_projects]
    counts = _count_conversations_for_projects(r, user_id, pids)
    out: List[Dict[str, Any]] = []
    for p, pid in zip(valid_projects, pids):
        row = dict(p)
        row["conversation_count"] = counts.get(pid, 0) if pid else 0
        out.append(row)
    return out


def _augment_project_with_conversation_count(user_id: str, project: Dict[str, Any]) -> Dict[str, Any]:
    """原样透传上游 project 的全部字段，仅附加 Flops 本端概念 conversation_count。
    绝不裁剪/白名单化字段——项目的字段形态完全由上游 FlowTaskServer(9999) 定义，
    EditProjectModal 等共享组件需要的 users/default_handler/*acceptance* 等一律直通。"""
    pid = str(project.get("id") or "").strip()
    out = dict(project)
    # 侧栏需要的会话计数（按反向索引算，未归档/已归档全部计数）
    out["conversation_count"] = (
        count_conversations_in_flowtask_project(
            redis_clients.redis_client_user, user_id, pid
        )
        if pid
        else 0
    )
    return out


@router.get("/api/flowtask/projects")
async def list_flowtask_projects_for_sidebar(
    user_id: str = Depends(get_current_user_id),
    include_archived: Optional[str] = Query(default=None, description="为 1/true 时包含已归档"),
) -> Dict[str, List[Dict[str, Any]]]:
    """侧栏拉项目列表：原样透传 FlowTask 项目（全字段），仅附加 conversation_count。"""
    token = get_user_access_token(user_id)
    if not token:
        raise HTTPException(status_code=401, detail="无法获取用户的访问令牌")
    inc = bool(include_archived) and str(include_archived).strip().lower() in {"1", "true", "yes"}
    try:
        projects = await get_projects_from_flowtask(user_id, token, include_archived=inc)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"FlowTask 服务暂不可用: {e}")
    augmented = await asyncio.to_thread(
        _augment_projects_with_conversation_counts,
        redis_clients.redis_client_user,
        user_id,
        projects,
    )
    return {"projects": augmented}


@router.get("/api/flowtask/projects/{project_id}")
async def get_flowtask_project_detail(
    project_id: str,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Dict[str, Any]]:
    """
    单个 FlowTask 项目详情：直接透传 FlowTask 数据并附加 conversation_count。
    鉴权/可见性完全由上游 FlowTaskServer(9999) 负责，Flops 只转发。
    """
    token = get_user_access_token(user_id)
    if not token:
        raise HTTPException(status_code=401, detail="无法获取用户的访问令牌")

    pid = str(project_id or "").strip()
    if not pid:
        raise HTTPException(status_code=400, detail="project_id 不能为空")

    try:
        raw = await get_project_from_flowtask(pid, access_token=token)
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))

    if not str(raw.get("id") or "").strip():
        raise HTTPException(status_code=404, detail="Project not found")
    return {
        "project": await asyncio.to_thread(
            _augment_project_with_conversation_count, user_id, raw
        )
    }


@router.post("/api/flowtask/projects/{project_id}")
async def update_flowtask_project_from_flops(
    project_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
) -> Dict[str, Dict[str, Any]]:
    """
    更新 FlowTask 项目（Web/Desktop 的 EditProjectModal 保存 / 归档走这里）。

    Body: 完整 project 对象（id 以路径为准，忽略 body 里的 id）。
    纯代理：不做归属校验、不裁剪字段，整对象透传给上游 /api/project upsert，
    可见性/鉴权完全由上游 FlowTaskServer(9999) 负责。
    """
    pid = str(project_id or "").strip()
    if not pid:
        raise HTTPException(status_code=400, detail="project_id 不能为空")

    token = get_user_access_token(user_id)
    if not token:
        raise HTTPException(status_code=401, detail="无法获取用户的访问令牌")

    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— request.json() 对不可信 HTTP 请求体的真实运行时防御，静态声明类型不保证
        body = {}

    # id 以路径为准；其余字段整对象透传给上游 /api/project upsert。
    out = dict(body)
    out["id"] = pid
    try:
        updated = await update_project_in_flowtask(out, access_token=token)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"FlowTask 更新项目失败: {e}")

    await _notify_sidebar_refresh(user_id, "project_update", x_client_instance_id)
    return {"project": _augment_project_with_conversation_count(user_id, updated)}


@router.delete("/api/flowtask/projects/{project_id}")
async def delete_flowtask_project_from_flops(
    project_id: str,
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
) -> Dict[str, Any]:
    """删除 FlowTask 项目（及其关联任务）。纯代理转发给上游 9999，可见性/鉴权由上游负责。"""
    pid = str(project_id or "").strip()
    if not pid:
        raise HTTPException(status_code=400, detail="project_id 不能为空")

    token = get_user_access_token(user_id)
    if not token:
        raise HTTPException(status_code=401, detail="无法获取用户的访问令牌")

    try:
        result = await delete_project_in_flowtask(pid, access_token=token)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"FlowTask 删除项目失败: {e}")

    await _notify_sidebar_refresh(user_id, "project_delete", x_client_instance_id)
    return result


@router.post("/api/flowtask/projects")
async def create_flowtask_project_from_flops(
    request: Request,
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
) -> Dict[str, Dict[str, Any]]:
    """
    在 FlowTask 创建项目（由 Flops 后端代为生成 id 并调 FlowTaskServer）。

    Body: 完整 project 对象（至少含 name）。整对象透传给上游，
    仅 id / users 由 Flops 钉死（id 服务端生成、owner 强制写入 users），
    default_handler / 验收设置等初始字段一律保留。
    Response: {"project": {...}}
    """
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— request.json() 对不可信 HTTP 请求体的真实运行时防御，静态声明类型不保证
        body = {}
    name = (body.get("name") or "").strip() if isinstance(body.get("name"), str) else ""
    if not name:
        raise HTTPException(status_code=400, detail="name 不能为空")
    description = body.get("description")
    if description is not None and not isinstance(description, str):
        raise HTTPException(status_code=400, detail="description 必须为字符串")

    token = get_user_access_token(user_id)
    if not token:
        raise HTTPException(status_code=401, detail="无法获取用户的访问令牌")

    new_pid = uuid.uuid4().hex
    try:
        project = await create_project_in_flowtask(
            user_id,
            token,
            project_id=new_pid,
            name=name,
            description=description or "",
            fields=body,
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"FlowTask 创建项目失败: {e}")

    await _notify_sidebar_refresh(user_id, "project_create", x_client_instance_id)
    return {"project": _augment_project_with_conversation_count(user_id, project)}


@router.post("/api/conversations/{conversation_id}/flowtask_project")
async def assign_conversation_flowtask_project(
    conversation_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
) -> Dict[str, Optional[str]]:
    """
    把会话移入某 FlowTask 项目，或移出（flowtask_project_id 传 null/空字符串）。

    Body: {"flowtask_project_id": string | null}
    Response: {"flowtask_project_id": string | null}
    """
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— request.json() 对不可信 HTTP 请求体的真实运行时防御，静态声明类型不保证
        body = {}

    r = _redis()
    raw = body.get("flowtask_project_id")
    # 解析意图：None/空串 => 设为未归属；非空字符串 => 校验后写入
    target_pid: Optional[str]
    if raw is None:
        target_pid = None
    elif isinstance(raw, str):
        s = raw.strip()
        if not s or s.lower() == "null":
            target_pid = None
        else:
            target_pid = s
    else:
        raise HTTPException(
            status_code=400, detail="flowtask_project_id must be string or null"
        )

    key = f"conversation:{user_id}:{conversation_id}"
    if not r.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")

    # 不做项目归属校验：project 的可见性/鉴权由上游 FlowTaskServer(9999) 负责。
    # 这里只写 Flops 自己的 conversation meta（按 user_id 命名空间隔离）。

    # 读 meta、改字段、回写。仅改根 meta，不动 messages/compaction 子键。
    raw_meta = r.get(key)
    if not raw_meta:
        raise HTTPException(status_code=404, detail="Conversation not found")
    try:
        meta_obj = json.loads(
            raw_meta.decode("utf-8") if isinstance(raw_meta, bytes) else str(raw_meta)
        )
    except Exception:
        raise HTTPException(status_code=500, detail="conversation meta unreadable")
    if not isinstance(meta_obj, dict):
        raise HTTPException(status_code=500, detail="conversation meta invalid")
    meta_obj = cast(Dict[str, Any], meta_obj)

    prev_pid = meta_obj.get("flowtask_project_id")
    if isinstance(prev_pid, str):
        prev_pid = prev_pid.strip() or None
    else:
        prev_pid = None

    prev_fid = meta_obj.get("flowtask_folder_id")
    if isinstance(prev_fid, str):
        prev_fid = prev_fid.strip() or None
    else:
        prev_fid = None

    if target_pid is None:
        meta_obj.pop("flowtask_project_id", None)
    else:
        meta_obj["flowtask_project_id"] = target_pid
    # 不变量：folder.project_id 必须等于 conversation.flowtask_project_id；
    # 改 project（含移出）一律清空 folder 归属，避免悬挂。
    if prev_pid != target_pid:
        meta_obj.pop("flowtask_folder_id", None)
    # 故意不更新 updated_at：改归属属于元数据整理，不算对话本体活动，
    # 避免侧栏（按 updated_at 倒序）把刚移动的老对话拽到顶部。
    r.set(key, json.dumps(meta_obj, ensure_ascii=False))

    # 维护反向索引
    if prev_pid and prev_pid != target_pid:
        remove_conversation_from_flowtask_project(
            r, user_id, prev_pid, conversation_id
        )
    if target_pid and target_pid != prev_pid:
        add_conversation_to_flowtask_project(
            r, user_id, target_pid, conversation_id
        )
    if prev_fid and prev_pid != target_pid:
        remove_conversation_from_flowtask_folder(
            r, user_id, prev_fid, conversation_id
        )

    if prev_pid != target_pid or prev_fid is not None:
        await _notify_sidebar_refresh(
            user_id, "conversation_project", x_client_instance_id,
        )
    return {"flowtask_project_id": target_pid}


# ---- FlowTask Project ↔ 子文件夹（Flops 自有，仅本端 Redis） -----------------
# 说明：文件夹是 Flops 本端 Redis 概念，按 user_id 命名空间隔离。这里不再对
# project_id 做任何归属/存在性校验——project 的鉴权与可见性完全交给上游
# FlowTaskServer(9999)，Flops 只做纯本地存储。


def _serialize_folder_for_api(f: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": str(f.get("id") or ""),
        "project_id": str(f.get("project_id") or ""),
        "parent_id": f.get("parent_id"),
        "name": str(f.get("name") or ""),
        "sort_key": f.get("sort_key"),
        "created_at": f.get("created_at"),
        "updated_at": f.get("updated_at"),
        "conversation_count": int(f.get("conversation_count") or 0),
    }


@router.get("/api/flowtask/projects/{project_id}/folders")
async def list_flowtask_folders_in_project(
    project_id: str,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, List[Dict[str, Any]]]:
    """列出某 FlowTask 项目下的（Flops）子文件夹。"""
    folders = list_flowtask_folders_for_project(redis_clients.redis_client_user, user_id, project_id)
    return {"folders": [_serialize_folder_for_api(f) for f in folders]}


@router.post("/api/flowtask/projects/{project_id}/folders")
async def create_flowtask_folder_in_project(
    project_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
) -> Dict[str, Dict[str, Any]]:
    """
    在 FlowTask 项目下新建文件夹。
    Body: {"name": str, "parent_id"?: null}  v1：parent_id 必须为 null
    """
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— request.json() 对不可信 HTTP 请求体的真实运行时防御，静态声明类型不保证
        body = {}
    name = body.get("name")
    if not isinstance(name, str):
        raise HTTPException(status_code=400, detail="name 必须为字符串")
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name 不能为空")
    if len(name) > 80:
        raise HTTPException(status_code=400, detail="name 过长（>80）")

    parent_id = body.get("parent_id")
    if parent_id is not None:
        # 预留：v1 仅允许根级文件夹
        raise HTTPException(status_code=400, detail="暂不支持嵌套文件夹")

    fid = "f_" + uuid.uuid4().hex
    now = utc_iso()
    folder: Dict[str, Any] = {
        "id": fid,
        "user_id": user_id,
        "project_id": str(project_id).strip(),
        "parent_id": None,
        "name": name,
        "sort_key": None,
        "created_at": now,
        "updated_at": now,
    }
    save_flowtask_folder(redis_clients.redis_client_user, user_id, folder)
    out = dict(folder)
    out["conversation_count"] = 0
    await _notify_sidebar_refresh(user_id, "folder_create", x_client_instance_id)
    return {"folder": _serialize_folder_for_api(out)}


@router.post("/api/flowtask/projects/{project_id}/folders/reorder")
async def reorder_flowtask_folders(
    project_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
) -> Dict[str, List[Dict[str, Any]]]:
    """
    项目内文件夹拖拽重排。
    Body: {"folder_ids": [fid1, fid2, ...]}  数组下标即新顺序。
    重写每个 folder 的 sort_key = i * 1000.0（步长留给将来不重写直接插入用）。
    入参须为该项目下所有现存 folder 的完整集合（前端发本地最新顺序前先 reload）。
    """
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— request.json() 对不可信 HTTP 请求体的真实运行时防御，静态声明类型不保证
        body = {}
    raw = body.get("folder_ids")
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="folder_ids 必须为数组")
    raw = cast(List[Any], raw)
    folder_ids: list[str] = []
    seen: set[str] = set()
    for x in raw:
        s = str(x or "").strip()
        if not s:
            continue
        if s in seen:
            raise HTTPException(status_code=400, detail="folder_ids 含重复项")
        seen.add(s)
        folder_ids.append(s)

    existing_ids = set(
        list_flowtask_folder_ids_for_project(redis_clients.redis_client_user, user_id, project_id)
    )
    if set(folder_ids) != existing_ids:
        raise HTTPException(
            status_code=400,
            detail="folder_ids 必须与该项目下现存文件夹完全一致",
        )

    now = utc_iso()
    for i, fid in enumerate(folder_ids):
        f = load_flowtask_folder(redis_clients.redis_client_user, user_id, fid)
        if not isinstance(f, dict):
            continue
        f["sort_key"] = float(i) * 1000.0
        f["updated_at"] = now
        save_flowtask_folder(redis_clients.redis_client_user, user_id, f)

    folders = list_flowtask_folders_for_project(
        redis_clients.redis_client_user, user_id, project_id
    )
    await _notify_sidebar_refresh(user_id, "folder_reorder", x_client_instance_id)
    return {"folders": [_serialize_folder_for_api(f) for f in folders]}


@router.patch("/api/flowtask/folders/{folder_id}")
async def patch_flowtask_folder(
    folder_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
) -> Dict[str, Dict[str, Any]]:
    """
    修改文件夹。Body 任一字段：
      - name?: str
      - sort_key?: any                # 预留排序值（前端可暂忽略）
      - parent_id?: null              # v1 仅允许 null（即根级）
    """
    folder = load_flowtask_folder(redis_clients.redis_client_user, user_id, folder_id)
    if not isinstance(folder, dict):
        raise HTTPException(status_code=404, detail="文件夹不存在")
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— request.json() 对不可信 HTTP 请求体的真实运行时防御，静态声明类型不保证
        body = {}

    changed = False
    if "name" in body:
        nm = body.get("name")
        if not isinstance(nm, str):
            raise HTTPException(status_code=400, detail="name 必须为字符串")
        nm2 = nm.strip()
        if not nm2:
            raise HTTPException(status_code=400, detail="name 不能为空")
        if len(nm2) > 80:
            raise HTTPException(status_code=400, detail="name 过长（>80）")
        if nm2 != str(folder.get("name") or ""):
            folder["name"] = nm2
            changed = True

    if "sort_key" in body:
        folder["sort_key"] = body.get("sort_key")
        changed = True

    if "parent_id" in body and body.get("parent_id") is not None:
        raise HTTPException(status_code=400, detail="暂不支持嵌套文件夹")

    if changed:
        folder["updated_at"] = utc_iso()
        save_flowtask_folder(redis_clients.redis_client_user, user_id, folder)
        await _notify_sidebar_refresh(user_id, "folder_patch", x_client_instance_id)

    out = dict(folder)
    out["conversation_count"] = count_conversations_in_flowtask_folder(
        redis_clients.redis_client_user, user_id, folder_id
    )
    return {"folder": _serialize_folder_for_api(out)}


@router.delete("/api/flowtask/folders/{folder_id}")
async def delete_flowtask_folder_endpoint(
    folder_id: str,
    hard: Optional[str] = Query(default=None, description="为 1/true 时同时删除文件夹内的会话；默认仅解绑"),
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
) -> Dict[str, Any]:
    """
    删除文件夹。默认 soft：成员会话保留，仅清空 flowtask_folder_id。
    `hard=true` 时也删除文件夹内的会话本身（连同 message / compaction 子键）。
    """
    folder = load_flowtask_folder(redis_clients.redis_client_user, user_id, folder_id)
    if not isinstance(folder, dict):
        raise HTTPException(status_code=404, detail="文件夹不存在")
    pid = str(folder.get("project_id") or "").strip()

    do_hard = bool(hard) and str(hard).strip().lower() in {"1", "true", "yes"}
    r = _redis()
    member_conv_ids = list_conversation_ids_in_flowtask_folder(
        r, user_id, folder_id
    )

    cleared: int = 0
    deleted: int = 0
    for cid in member_conv_ids:
        key = f"conversation:{user_id}:{cid}"
        if not r.exists(key):
            continue
        if do_hard:
            # 删除会话（与 DELETE /api/conversations/{id} 行为对齐：清子键 + 反向索引）
            try:
                # message_order / compaction_order 由 _write_messages/_write_compactions 写入；
                # 这里直接删根 key 并清反向索引；后续 list_keys 会自然忽略孤儿子键。
                r.delete(key)
                r.srem(f"conversations:{user_id}", cid)
                if pid:
                    remove_conversation_from_flowtask_project(
                        r, user_id, pid, cid
                    )
                deleted += 1
            except Exception:
                logging.getLogger(__name__).warning(
                    "hard-delete conv from folder failed uid=%s fid=%s cid=%s",
                    user_id, folder_id, cid,
                )
        else:
            # soft：仅清掉 conv.meta.flowtask_folder_id
            try:
                raw_meta = r.get(key)
                if not raw_meta:
                    continue
                meta_obj = json.loads(
                    raw_meta.decode("utf-8") if isinstance(raw_meta, bytes) else str(raw_meta)
                )
                if not isinstance(meta_obj, dict):
                    continue
                meta_obj = cast(Dict[str, Any], meta_obj)
                if isinstance(meta_obj.get("flowtask_folder_id"), str):
                    meta_obj.pop("flowtask_folder_id", None)
                    meta_obj["updated_at"] = utc_iso()
                    r.set(key, json.dumps(meta_obj, ensure_ascii=False))
                    cleared += 1
            except Exception:
                logging.getLogger(__name__).warning(
                    "soft-clear folder_id failed uid=%s fid=%s cid=%s",
                    user_id, folder_id, cid,
                )

    delete_flowtask_folder(r, user_id, folder_id)
    await _notify_sidebar_refresh(user_id, "folder_delete", x_client_instance_id)
    return {
        "deleted_folder_id": folder_id,
        "hard": do_hard,
        "conversations_cleared": cleared,
        "conversations_deleted": deleted,
    }


@router.post("/api/conversations/{conversation_id}/placement")
async def place_conversation_in_project_and_folder(
    conversation_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
) -> Dict[str, Optional[str]]:
    """
    原子设置会话的「项目 + 文件夹」归属。

    Body 可任意组合：
      - flowtask_project_id?: string | null   省略则保持不变；显式 null/'' 表示移出项目
      - flowtask_folder_id?:  string | null   省略则保持不变；显式 null/'' 表示移出文件夹

    服务端不变量：
      - 若设置 folder_id 非空，则该 folder 的 project_id 必须等于最终的 project_id
      - 若 project 改变（含移出），强制清空 folder_id
    """
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— request.json() 对不可信 HTTP 请求体的真实运行时防御，静态声明类型不保证
        body = {}

    r = _redis()
    key = f"conversation:{user_id}:{conversation_id}"
    if not r.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")
    raw_meta = r.get(key)
    if not raw_meta:
        raise HTTPException(status_code=404, detail="Conversation not found")
    try:
        meta_obj = json.loads(
            raw_meta.decode("utf-8") if isinstance(raw_meta, bytes) else str(raw_meta)
        )
    except Exception:
        raise HTTPException(status_code=500, detail="conversation meta unreadable")
    if not isinstance(meta_obj, dict):
        raise HTTPException(status_code=500, detail="conversation meta invalid")
    meta_obj = cast(Dict[str, Any], meta_obj)

    prev_pid = meta_obj.get("flowtask_project_id")
    prev_pid = prev_pid.strip() if isinstance(prev_pid, str) and prev_pid.strip() else None
    prev_fid = meta_obj.get("flowtask_folder_id")
    prev_fid = prev_fid.strip() if isinstance(prev_fid, str) and prev_fid.strip() else None

    has_proj_field = "flowtask_project_id" in body
    has_folder_field = "flowtask_folder_id" in body

    # 解析 project
    new_pid = prev_pid
    if has_proj_field:
        rp = body.get("flowtask_project_id")
        if rp is None:
            new_pid = None
        elif isinstance(rp, str):
            s = rp.strip()
            new_pid = None if (not s or s.lower() == "null") else s
        else:
            raise HTTPException(
                status_code=400, detail="flowtask_project_id must be string or null"
            )

    # 解析 folder（默认沿用旧值；若 project 变化则强制清空）
    new_fid = prev_fid
    if has_folder_field:
        rf = body.get("flowtask_folder_id")
        if rf is None:
            new_fid = None
        elif isinstance(rf, str):
            s = rf.strip()
            new_fid = None if (not s or s.lower() == "null") else s
        else:
            raise HTTPException(
                status_code=400, detail="flowtask_folder_id must be string or null"
            )
    if new_pid != prev_pid and not has_folder_field:
        new_fid = None

    # 不做 project 归属校验：project 鉴权/可见性交给上游 FlowTaskServer(9999)。
    # folder 是 Flops 本端概念，下面仍校验其存在性与 project_id 一致性（本地不变量）。

    # 校验 folder：必须存在且 project_id 与最终 new_pid 一致
    if new_fid is not None:
        if new_pid is None:
            raise HTTPException(
                status_code=400, detail="设置 flowtask_folder_id 必须同时归属某个 project",
            )
        folder = load_flowtask_folder(r, user_id, new_fid)
        if not isinstance(folder, dict):
            raise HTTPException(status_code=404, detail="文件夹不存在")
        if str(folder.get("project_id") or "").strip() != new_pid:
            raise HTTPException(
                status_code=400, detail="文件夹不属于该 FlowTask 项目"
            )

    # 写回 meta
    if new_pid is None:
        meta_obj.pop("flowtask_project_id", None)
    else:
        meta_obj["flowtask_project_id"] = new_pid
    if new_fid is None:
        meta_obj.pop("flowtask_folder_id", None)
    else:
        meta_obj["flowtask_folder_id"] = new_fid
    # 故意不更新 updated_at：改归属属于元数据整理，不算对话本体活动，
    # 避免侧栏（按 updated_at 倒序）把刚移动的老对话拽到顶部。
    r.set(key, json.dumps(meta_obj, ensure_ascii=False))

    # 维护反向索引
    if prev_pid and prev_pid != new_pid:
        remove_conversation_from_flowtask_project(
            r, user_id, prev_pid, conversation_id
        )
    if new_pid and new_pid != prev_pid:
        add_conversation_to_flowtask_project(
            r, user_id, new_pid, conversation_id
        )
    if prev_fid and prev_fid != new_fid:
        remove_conversation_from_flowtask_folder(
            r, user_id, prev_fid, conversation_id
        )
    if new_fid and new_fid != prev_fid:
        add_conversation_to_flowtask_folder(
            r, user_id, new_fid, conversation_id
        )

    if prev_pid != new_pid or prev_fid != new_fid:
        await _notify_sidebar_refresh(
            user_id, "conversation_placement", x_client_instance_id,
        )
    return {
        "flowtask_project_id": new_pid,
        "flowtask_folder_id": new_fid,
    }


# ---- FlowTask Task 代理（CRUD + WS） ----------------------------------------
# 这些端点是纯代理：Flops 不做任何鉴权/归属校验，收到请求原样转发给上游
# FlowTaskServer(9999)，由 9999 自己负责鉴权、可见性过滤与字段约束。
# Flops 只做两件事：
#   1) 用 Depends(get_current_user_id) 确认调用者已登录（身份透传，非授权）
#   2) 透传 Authorization / X-Client-Instance-Id 给上游，使其 _extract_origin_from_request
#      能解析 origin_user_id / origin_device_name / origin_token_hash / origin_client_instance_id
#      并写进 WS 广播 payload，前端按 origin_client_instance_id 自跳过自回显


def _collect_origin_headers(request: Request, fallback_access_token: Optional[str] = None) -> Dict[str, str]:
    """Build safe upstream identity/attribution headers for a FlowTask write.

    Cookie-authenticated Flops requests do not expose an Authorization header
    to the browser.  The gateway has already authenticated ``user_id`` and
    may therefore add that user's server-side access token for the loopback
    FlowTask request.  This is needed so new periodic schedules inherit that
    identity's persisted timezone rather than a process/default timezone.
    """
    out: Dict[str, str] = {}
    auth = (request.headers.get("Authorization") or "").strip()
    if auth:
        out["Authorization"] = auth
    elif fallback_access_token:
        out["Authorization"] = f"Bearer {fallback_access_token}"
    cid = (request.headers.get("X-Client-Instance-Id") or "").strip()
    if cid:
        out["X-Client-Instance-Id"] = cid
    for k, v in request.headers.items():
        if k.lower().startswith("x-origin-"):
            sv = (v or "").strip()
            if sv:
                out[k] = sv
    time_zone = (request.headers.get("X-Flops-Time-Zone") or "").strip()
    if time_zone:
        # Informational only: FlowTaskServer resolves the setting from the
        # authenticated identity in Redis, never from this client header.
        out["X-Flops-Time-Zone"] = time_zone
    return out


def _get_flowtask_ws_url(base_url: str, project_id: str) -> str:
    """把 http(s)://host/... 改成 ws(s)://host/api/ws/project/{pid}。"""
    base = (base_url or "").rstrip("/")
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://"):]
    else:
        ws_base = base
    return f"{ws_base}/api/ws/project/{project_id}"


@router.get("/api/flowtask/tasks")
async def list_flowtask_tasks(
    project_id: Optional[str] = Query(default=None),
    include_archived: Optional[str] = Query(default=None),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, List[Dict[str, Any]]]:
    """拉取任务列表：仅支持按 project_id 拉取。可见性由上游 9999 过滤。"""
    pid = (project_id or "").strip()
    if not pid:
        raise HTTPException(status_code=400, detail="project_id 不能为空")
    token = get_user_access_token(user_id)
    if not token:
        raise HTTPException(status_code=401, detail="无法获取用户的访问令牌")
    inc = bool(include_archived) and str(include_archived).strip().lower() in {"1", "true", "yes"}
    try:
        tasks = await get_tasks_from_flowtask(
            user_id, token, pid, include_archived=inc
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"FlowTask 服务暂不可用: {e}")
    return {"tasks": tasks if isinstance(tasks, list) else []}  # pyright: ignore[reportUnnecessaryIsInstance] —— 声明类型是契约，上游 FlowTaskServer HTTP 响应未必真的是 list，运行时防御


@router.get("/api/flowtask/task_subtree")
async def get_flowtask_task_subtree(
    project_id: Optional[str] = Query(default=None),
    task_id: Optional[str] = Query(default=None),
    include_archived: Optional[str] = Query(default=None),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """给定项目内某任务，返回「该任务 + 其全部后代（沿 childrenId 向下）」的文本子树。
    复用 build_task_tree_lines（与 agent 的 show_task_tree_in_project 同一渲染），供前端
    flowtask_subtree 引用在插入时把 content_md 内嵌为 excerpt。"""
    pid = (project_id or "").strip()
    tid = (task_id or "").strip()
    if not pid or not tid:
        raise HTTPException(status_code=400, detail="project_id 和 task_id 不能为空")
    token = get_user_access_token(user_id)
    if not token:
        raise HTTPException(status_code=401, detail="无法获取用户的访问令牌")
    inc = bool(include_archived) and str(include_archived).strip().lower() in {"1", "true", "yes"}
    try:
        tasks = await get_tasks_from_flowtask(
            user_id, token, pid, include_archived=inc
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"FlowTask 服务暂不可用: {e}")
    all_tasks = tasks if isinstance(tasks, list) else []  # pyright: ignore[reportUnnecessaryIsInstance] —— 声明类型是契约，上游 FlowTaskServer HTTP 响应未必真的是 list，运行时防御
    by_id: Dict[str, Dict[str, Any]] = {
        str(t.get("id")): t
        for t in all_tasks
        if isinstance(t, dict) and t.get("id") is not None  # pyright: ignore[reportUnnecessaryIsInstance] —— 同上，元素形状不受声明类型保证
    }
    root = by_id.get(tid)
    if not root:
        raise HTTPException(status_code=404, detail="任务不存在或不在该项目")
    subtree_ids = {tid} | _descendants_set_via_children_id(tid, by_id)
    subtree_tasks = [by_id[i] for i in subtree_ids if i in by_id]
    root_title = (str(root.get("title") or "").strip().replace("\n", " ")) or "（无标题任务）"
    # 附带对 agent 最有用的字段：截止/优先级/备注；短 id（与默认树视图一致，可读优先）
    include_fields = ["enddatetime", "priority", "note"]
    lines, _meta = build_task_tree_lines(
        subtree_tasks,
        f"任务子树：{root_title}（含该任务及全部后代/前置链）",
        short_task_ids=True,
        include_task_fields=include_fields,
    )
    return {
        "project_id": pid,
        "task_id": tid,
        "root_title": root_title,
        "task_count": len(subtree_tasks),
        "tree": "\n".join(lines),
    }


@router.get("/api/flowtask/allocate_task_ids")
async def allocate_flowtask_task_ids(
    count: int = Query(default=1, ge=1, le=50),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, List[str]]:
    """透传上游 GET /api/allocate_task_ids；只校验登录，不读项目。"""
    try:
        ids = await allocate_task_ids_from_flowtask(count=count)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"FlowTask 服务暂不可用: {e}")
    return {"ids": ids}


@router.post("/api/flowtask/add_task")
async def add_flowtask_task(
    request: Request,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """新建任务：body 是上游 add_task 期望的 task dict（须含 project_id）。
    纯代理：不做归属校验、不改写 users/creator，原样转发给 9999。"""
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— request.json() 对不可信 HTTP 请求体的真实运行时防御，静态声明类型不保证
        raise HTTPException(status_code=400, detail="body 必须为 JSON 对象")

    try:
        result = await add_task_in_flowtask(
            body, origin=_collect_origin_headers(request, get_user_access_token(user_id))
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"FlowTask add_task 失败: {e}")
    return result


@router.post("/api/flowtask/update_tasks")
async def update_flowtask_task(
    request: Request,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """更新任务：body 是 update_tasks dict（须含 id）。
    纯代理：不做归属校验、不锁 project_id/creator/users，原样转发给 9999。"""
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— request.json() 对不可信 HTTP 请求体的真实运行时防御，静态声明类型不保证
        raise HTTPException(status_code=400, detail="body 必须为 JSON 对象")
    tid = str(body.get("id") or "").strip()
    if not tid:
        raise HTTPException(status_code=400, detail="id 不能为空")

    try:
        result = await update_task_in_flowtask(
            body, origin=_collect_origin_headers(request, get_user_access_token(user_id))
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"FlowTask update_tasks 失败: {e}")
    return result


@router.post("/api/flowtask/delete_task")
async def delete_flowtask_task(
    request: Request,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """删除任务：body {"task_id": "..."}；纯代理转发给 9999。"""
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— request.json() 对不可信 HTTP 请求体的真实运行时防御，静态声明类型不保证
        raise HTTPException(status_code=400, detail="body 必须为 JSON 对象")
    tid = str(body.get("task_id") or "").strip()
    if not tid:
        raise HTTPException(status_code=400, detail="task_id 不能为空")

    try:
        result = await delete_task_in_flowtask(
            tid, origin=_collect_origin_headers(request, get_user_access_token(user_id))
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        detail: Any = "FlowTask delete_task 失败"
        if 400 <= status < 500:
            try:
                payload: Any = exc.response.json()
                if isinstance(payload, dict):
                    detail = cast(Dict[str, Any], payload).get("detail") or detail
            except ValueError:
                pass
        else:
            status = 502
        raise HTTPException(status_code=status, detail=detail) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="FlowTask delete_task 服务暂不可用") from exc
    return result


@router.post("/api/flowtask/move_task_to_project")
async def move_flowtask_task(
    request: Request,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """跨项目移动子树：body {"task_id","target_project_id","global_position"?}；
    纯代理转发给 9999。"""
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— request.json() 对不可信 HTTP 请求体的真实运行时防御，静态声明类型不保证
        raise HTTPException(status_code=400, detail="body 必须为 JSON 对象")
    tid = str(body.get("task_id") or "").strip()
    tpid = str(body.get("target_project_id") or "").strip()
    if not tid:
        raise HTTPException(status_code=400, detail="task_id 不能为空")
    if not tpid:
        raise HTTPException(status_code=400, detail="target_project_id 不能为空")
    gp = body.get("global_position")
    if gp is not None and not isinstance(gp, dict):
        raise HTTPException(status_code=400, detail="global_position 必须为对象")
    gp = cast(Optional[Dict[str, Any]], gp)

    try:
        result = await move_task_to_project_in_flowtask(
            tid,
            tpid,
            global_position=gp,
            origin=_collect_origin_headers(request, get_user_access_token(user_id)),
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"FlowTask move_task_to_project 失败: {e}")
    return result


@router.websocket("/api/flowtask/ws/project/{project_id}")
async def flowtask_proxy_websocket(websocket: WebSocket, project_id: str) -> None:
    """把浏览器 WebSocket 双向转发到 FlowTaskServer 的 /api/ws/project/{pid}。
    照抄 flowdoc_proxy_websocket 结构：query 取 access_token → 解析 user_id（仅认证）→ connect 上游。
    项目可见性由上游 9999 负责，Flops 不做 owner 校验。"""
    query_string = (websocket.scope.get("query_string") or b"").decode("utf-8")
    qs_pairs: List[Tuple[str, str]] = []
    token: Optional[str] = None
    for part in query_string.split("&"):
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
            v_dec = unquote(v)
            if k == "access_token":
                token = v_dec
            qs_pairs.append((k, v_dec))
        else:
            qs_pairs.append((part, ""))

    # cookie 模式（浏览器无 JS token）：query 无有效 access_token 时回退 SSO Cookie，
    # 并补进转发 query（上游 9999 的 _ws_auth_user_id 读 ?access_token=），Bearer 头也随之带上。
    if not token or token in ("null", "undefined"):
        _ck = ws_access_token(websocket)
        if _ck:
            token = _ck
            if not any(k == "access_token" for k, _ in qs_pairs):
                qs_pairs.append(("access_token", _ck))
    user_id: Optional[str] = None
    if token and redis_clients.redis_client_user is not None:
        try:
            user_id = get_user_id_from_token(token, redis_clients.redis_client_user)  # pyright: ignore[reportArgumentType] —— user_system 是独立子模块，其签名标的是 redis.Redis；同一份 redis-py 实例满足两边
        except Exception:
            user_id = None
    if not user_id:
        await websocket.close(code=4401, reason="Missing or invalid access_token (query/cookie)")
        return

    pid = str(project_id or "").strip()
    if not pid:
        await websocket.close(code=4400, reason="missing project_id")
        return

    base_url = FLOWTASK_SERVER_URL
    if not base_url:
        await websocket.close(code=1011, reason="FLOWTASK_SERVER_URL not configured")
        return
    upstream_url = _get_flowtask_ws_url(base_url, pid)
    if qs_pairs:
        upstream_url = upstream_url + "?" + urlencode(qs_pairs)

    try:
        import websockets
    except ImportError:
        await websocket.close(code=1011, reason="websockets package required for FlowTask proxy")
        return

    extra_headers: Dict[str, str] = origin_headers()
    if token and token.strip():
        extra_headers["Authorization"] = f"Bearer {token.strip()}"

    await websocket.accept()

    async def run_proxy():
        remote = None
        try:
            remote = await websockets.connect(
                upstream_url,
                extra_headers=extra_headers if extra_headers else None,
            )
            closed = asyncio.Event()

            async def from_client():
                try:
                    while not closed.is_set():
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        if msg.get("type") == "websocket.receive":
                            if "bytes" in msg:
                                await remote.send(msg["bytes"])
                            elif "text" in msg:
                                await remote.send(msg["text"])
                except WebSocketDisconnect:
                    pass
                except Exception:
                    pass
                finally:
                    closed.set()
                    if remote and not remote.closed:
                        await remote.close()

            async def from_remote():
                try:
                    while not closed.is_set() and remote and not remote.closed:
                        try:
                            message = await asyncio.wait_for(remote.recv(), timeout=1.0)
                            if isinstance(message, bytes):
                                await websocket.send_bytes(message)
                            else:
                                await websocket.send_text(message)
                        except asyncio.TimeoutError:
                            continue
                except Exception:
                    pass
                finally:
                    closed.set()

            await asyncio.gather(from_client(), from_remote())
        except WebSocketDisconnect:
            pass
        except Exception as e:
            logging.getLogger(__name__).exception(
                "flowtask ws proxy error (check FLOWTASK_SERVER_URL, shared Redis): %s", e,
            )
        finally:
            if remote and not remote.closed:
                await remote.close()
            try:
                await websocket.close()
            except Exception:
                pass

    await run_proxy()


async def _flowtask_events_page(user_id: str, scope: str, entity_id: str,
                               limit: int, cursor: Optional[str]) -> Dict[str, Any]:
    token = get_user_access_token(user_id)
    if not token:
        raise HTTPException(status_code=401, detail="无法获取用户的访问令牌")
    try:
        return await get_task_events_from_flowtask(user_id, token, scope, entity_id,
                                                  limit=limit, cursor=cursor)
    except httpx.HTTPStatusError as exc:
        # Do not include upstream request URLs (they contain an access token).
        status = exc.response.status_code
        raise HTTPException(status_code=status if status in {400, 401, 403, 404, 422} else 502,
                            detail="无法读取任务流水") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="任务流水服务暂不可用") from exc


@router.get("/api/flowtask/tasks/{task_id}/events")
async def list_flowtask_task_events(task_id: str,
                                   limit: int = Query(default=50, ge=1, le=200),
                                   cursor: Optional[str] = Query(default=None),
                                   user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    return await _flowtask_events_page(user_id, "tasks", task_id, limit, cursor)


@router.get("/api/flowtask/projects/{project_id}/events")
async def list_flowtask_project_events(project_id: str,
                                      limit: int = Query(default=50, ge=1, le=200),
                                      cursor: Optional[str] = Query(default=None),
                                      user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    return await _flowtask_events_page(user_id, "projects", project_id, limit, cursor)

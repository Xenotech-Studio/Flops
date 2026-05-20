"""
Agent-field (agentf) and agent-profile routes.

GET/PUT/POST /api/agentf
GET          /api/agentf/agent-ids
PUT          /api/agentf/agent-order
GET          /api/agent/field-templates
GET          /api/agent/profile
PUT          /api/agent/profile
"""
import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

import app_state
from agentf_system.storage import (
    get_agentf_text,
    set_agentf_text,
    get_agent_profile,
    set_agent_profile,
    is_valid_bound_agent_id,
    list_agentf_soul_agent_ids,
    set_user_agentf_id_order,
    normalize_agentf_file_param,
    max_chars_for_path,
)
from agentf_system.field_templates import build_agent_field_templates_payload

router = APIRouter()
get_current_user_id = app_state.get_current_user_id


@router.get("/api/agentf")
async def get_agentf(
    file: str = Query(..., description="逻辑路径，如 default/SOUL.md、default/MEMORY.md"),
    meta: Optional[str] = Query(None, description="传 1/true 时返回 JSON（含 max_chars）；否则仅返回文件正文 text/plain"),
    user_id: str = Depends(get_current_user_id),
):
    """
    读取当前用户的逻辑 agent 文件。允许：
    <agent_id>/SOUL.md、MEMORY.md、MEMORY_RECENT.md、memory/YYYY-MM-DD.md。
    例：GET /api/agentf?file=default/SOUL.md&meta=1
    """
    if not app_state.redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    try:
        rel = normalize_agentf_file_param(file)
        text = get_agentf_text(app_state.redis_client_user, user_id, rel)
        max_c = max_chars_for_path(rel)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    want_meta = str(meta or "").strip().lower() in ("1", "true", "yes", "on")
    if want_meta:
        return {"content": text, "file": rel, "max_chars": max_c}
    return PlainTextResponse(text, media_type="text/plain; charset=utf-8")


@router.put("/api/agentf")
@router.post("/api/agentf")
async def put_agentf(
    request: Request,
    file: str = Query(..., description="逻辑路径，如 default/SOUL.md"),
    user_id: str = Depends(get_current_user_id),
):
    """
    写入逻辑 agent 文件。Body 可为 text/plain（全文）或 JSON {"content":"..."}。
    例：POST /api/agentf?file=default/SOUL.md
    """
    if not app_state.redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    try:
        rel = normalize_agentf_file_param(file)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    raw = await request.body()
    ct = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ct == "application/json":
        try:
            obj = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="invalid JSON body")
        if not isinstance(obj, dict) or "content" not in obj:
            raise HTTPException(status_code=400, detail='JSON body must include "content" string field')
        c = obj.get("content")
        if c is not None and not isinstance(c, str):
            raise HTTPException(status_code=400, detail="content must be a string")
        payload_text = c if isinstance(c, str) else ""
    else:
        payload_text = raw.decode("utf-8", errors="replace")
    try:
        saved = set_agentf_text(app_state.redis_client_user, user_id, rel, payload_text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    max_c = max_chars_for_path(rel)
    return {"message": "ok", "content": saved, "file": rel, "max_chars": max_c}


@router.get("/api/agentf/agent-ids")
async def list_user_agentf_agent_ids(user_id: str = Depends(get_current_user_id)):
    """返回当前用户已存在 SOUL 键的逻辑 agent_id 列表（默认字母序；若用户在设置中保存过顺序则按该顺序）。"""
    if not app_state.redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    ids = list_agentf_soul_agent_ids(app_state.redis_client_user, user_id)
    return {"agent_ids": ids}


@router.put("/api/agentf/agent-order")
async def put_user_agentf_order(request: dict, user_id: str = Depends(get_current_user_id)):
    """保存逻辑 agent 的全序；列表首项即为新建对话默认绑定的 agent（与 GET agent-ids 顺序一致）。body: { agent_ids: string[] }"""
    if not app_state.redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    if not isinstance(request, dict):
        raise HTTPException(status_code=400, detail="invalid body")
    raw = request.get("agent_ids")
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="agent_ids must be a list")
    try:
        set_user_agentf_id_order(app_state.redis_client_user, user_id, [str(x) for x in raw])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    ids = list_agentf_soul_agent_ids(app_state.redis_client_user, user_id)
    return {"agent_ids": ids}


@router.get("/api/agent/field-templates")
async def get_agent_field_templates(user_id: str = Depends(get_current_user_id)):
    """
    快捷模板：按编辑目标（soul、memory_long、memory_recent）分列表；非「一键填多文件」。
    defaults.new_agent_soul 与 prompts.DEFAULT_SOUL_SEED_FOR_NEW_USER 一致。
    """
    return build_agent_field_templates_payload()


@router.get("/api/agent/profile")
async def get_agent_profile_api(
    agent_id: str = Query(..., description="逻辑 agent_id"),
    user_id: str = Depends(get_current_user_id),
):
    """读取 agent 的显示名、称呼名（对话气泡与 system 注入用）。"""
    if not app_state.redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    aid = (agent_id or "").strip()
    if not is_valid_bound_agent_id(aid):
        raise HTTPException(status_code=400, detail="invalid agent_id")
    return get_agent_profile(app_state.redis_client_user, user_id, aid)


@router.post("/api/agentf/encrypt")
async def upgrade_agent_to_encrypted(
    request: dict, user_id: str = Depends(get_current_user_id)
):
    """把已有 agent 升级成 encrypted=True 并写入 k_agent_blob。
    body: { agent_id: string, k_agent_blob: string(base64) [, k_agent_envelope: string] }

    - k_agent_blob 是 client 用本机 K_user AES-GCM 包好的 K_agent（base64）
    - k_agent_envelope 可选，用 steven.pub 包 K_agent 的 boss-recovery 后门（Tier 3）
    - 服务端从不持有 K_agent 明文；只透传这两个 blob

    幂等：已经 encrypted=True 的 agent 再调一次 = 重新设置 blob（适合换 K_user 后重封）。
    需要 contextvar 里有 K_agent 才能写（同 chat_v2 一样的 fail-loud 保护）—— 实际
    实现：临时清 encrypted 标志、写完字段、重新 encrypted=True，避免 _save_agent_record
    走加密路径。
    """
    if not app_state.redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    raw_id = request.get("agent_id")
    if not isinstance(raw_id, str) or not is_valid_bound_agent_id(raw_id.strip()):
        raise HTTPException(status_code=400, detail="invalid or missing agent_id")
    aid = raw_id.strip()
    k_agent_blob = (request.get("k_agent_blob") or "").strip()
    if not k_agent_blob:
        raise HTTPException(status_code=400, detail="k_agent_blob is required")
    k_agent_envelope = (request.get("k_agent_envelope") or "").strip() or None

    # 直接走 raw Redis 路径写：避免 _save_agent_record 的加密分支需要 K_agent contextvar。
    # 这是 "agent record upgrade to encrypted" 的特殊 one-time 路径，不走加密滤镜。
    import json as _json
    from agentf_system.storage import _agent_record_key, _user_agents_set_key, _parse_agent_record
    key = _agent_record_key(user_id, aid)
    raw = app_state.redis_client_user.get(key)
    rec = _parse_agent_record(raw) if raw else None
    if not rec:
        raise HTTPException(status_code=404, detail="agent not found")
    # 如果原来 encrypted=True 而 contextvar 没 K_agent，_parse_agent_record 已经把
    # ciphertext 字段透传留下；我们 in-place 覆盖标志 + blob 并照样落地
    rec["encrypted"] = True
    rec["k_agent_blob"] = k_agent_blob
    if k_agent_envelope:
        rec["k_agent_envelope"] = k_agent_envelope
    app_state.redis_client_user.set(key, _json.dumps(rec, ensure_ascii=False))
    app_state.redis_client_user.sadd(_user_agents_set_key(user_id), aid)
    return {"ok": True, "agent_id": aid, "encrypted": True}


@router.put("/api/agent/profile")
async def put_agent_profile_api(request: dict, user_id: str = Depends(get_current_user_id)):
    """更新 agent 显示名 / 称呼名。body: { agent_id, display_name?, call_name? }；缺省字段表示不修改，空字符串表示清除。"""
    if not app_state.redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    raw_id = request.get("agent_id")
    if not isinstance(raw_id, str) or not is_valid_bound_agent_id(raw_id.strip()):
        raise HTTPException(status_code=400, detail="invalid or missing agent_id")
    aid = raw_id.strip()
    display_name = request["display_name"] if "display_name" in request else None
    call_name = request["call_name"] if "call_name" in request else None
    if display_name is not None and not isinstance(display_name, str):
        raise HTTPException(status_code=400, detail="display_name must be a string")
    if call_name is not None and not isinstance(call_name, str):
        raise HTTPException(status_code=400, detail="call_name must be a string")
    try:
        return set_agent_profile(
            app_state.redis_client_user,
            user_id,
            aid,
            display_name=display_name,
            call_name=call_name,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

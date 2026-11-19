"""Dream（记忆整理）路由。见 docs/devdoc/MEMORY_DREAM.md。

- POST /api/agent/{agent_id}/dream   手动触发（仅后端，开发/测试用）
- POST /internal/dream/tick          定时心跳入口（cron 打，绑 127.0.0.1 + 内部 token）

手动触发的 K_agent 来源：
- 现场路径：请求带 X-Flops-K-Agent-Wire header（base64(RSA-OAEP(K_agent, transport.pub))），
  与 chat_v2 / agentf 同形态 → 解出塞 contextvar → 直接跑（不需设备协助）。
- 无 wire 且 agent 加密：run_dream_sync 守卫会拒（缺 K_agent）→ 返回 409，提示走设备协助
  （设备协助 compute_kagent_wire 通道为后续步骤，本文件先留 TODO）。
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
from infra.transport_key import TRANSPORT_KEY
from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id
from flops_agent.crypto import decrypt_with_transport_priv
import os
import uuid
from infra.time_policy import user_local_date, utc_now
from typing import Any, Dict, Generator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from agent.memory_system.dream import dream_enabled, run_dream_sync

router = APIRouter()

# 单 agent dream 的最长占用（防并发 + 死锁兜底），秒
_DREAM_LOCK_TTL = 1800
# 全局 tick 锁 TTL（略小于 cron 间隔），秒
_DREAM_TICK_LOCK_TTL = 3000


@contextlib.contextmanager
def _request_kagent_context(request: Request) -> Generator[None, None, None]:
    """带 X-Flops-K-Agent-Wire 就解出 K_agent 塞 contextvar；无则不设（加密 agent 上层会拒）。

    与 routers/agentf.py._request_kagent_context 同形态。
    """
    wire_b64 = (request.headers.get("X-Flops-K-Agent-Wire", "") or "").strip()
    token = None
    if wire_b64:
        try:
            from agent.crypto_system.crypto_context import set_active_kagent
            kagent_bytes = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(wire_b64))
            if len(kagent_bytes) != 32:
                raise ValueError(f"K_agent must be 32 bytes (got {len(kagent_bytes)})")
            token = set_active_kagent(kagent_bytes)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"X-Flops-K-Agent-Wire decrypt failed: {e}")
    try:
        yield
    finally:
        if token is not None:
            try:
                from agent.crypto_system.crypto_context import clear_active_kagent
                clear_active_kagent(token)
            except Exception:
                pass


def _resolve_user_model(user_id: str) -> str:
    try:
        from agent.llm_system.model_config import get_user_selected_model
        return (get_user_selected_model(user_id) or "").strip()
    except Exception:
        return ""


@router.post("/api/agent/{agent_id}/dream")
async def trigger_dream(
    agent_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """手动跑一次 dream（同步：等整理完返回结果，便于开发测试）。

    加密 agent 请带 X-Flops-K-Agent-Wire header；否则返回 409。
    """
    if not dream_enabled():
        raise HTTPException(status_code=503, detail="dream disabled (FLOPS_MEMORY_DREAM=0)")
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    aid = (agent_id or "").strip()
    if not aid:
        raise HTTPException(status_code=400, detail="agent_id required")

    dream_run_id = f"dream-{uuid.uuid4().hex[:10]}"
    # Run IDs use UTC to remain globally sortable; daily-memory partitioning is
    # intentionally the authenticated user's calendar day.
    ts = utc_now().strftime("%Y%m%dT%H%M%S") + f"-{uuid.uuid4().hex[:4]}"
    today_iso = user_local_date(r, user_id).isoformat()
    model = _resolve_user_model(user_id)
    if not model:
        raise HTTPException(status_code=503, detail="no model resolved for user")

    lock_key = f"dream:lock:{user_id}:{aid}"
    if not r.set(lock_key, dream_run_id, nx=True, ex=_DREAM_LOCK_TTL):
        return JSONResponse(
            status_code=409,
            content={"ok": False, "error": "dream already running for this agent"},
        )
    try:
        # K_agent（若带 wire）在本 with 内进 contextvar；asyncio.to_thread 会复制 context 到线程，
        # 故 run_dream_sync（同步、含阻塞 LLM）在线程里仍读得到 K_agent，且不堵事件循环。
        with _request_kagent_context(request):
            result = await asyncio.to_thread(
                run_dream_sync, r, user_id, aid, dream_run_id, model, today_iso, now_ts=ts
            )
    finally:
        try:
            r.delete(lock_key)
        except Exception:
            pass

    note = (result or {}).get("note") or ""
    if not (result or {}).get("ok") and "K_agent" in note:
        # 加密 agent 未带 wire → 提示走现场 wire 或（后续）设备协助
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "dream_run_id": dream_run_id,
                "error": "encrypted agent needs K_agent: pass X-Flops-K-Agent-Wire header "
                         "(device-assist path pending)",
                "detail": note,
            },
        )
    return {"dream_run_id": dream_run_id, "result": result}


@router.post("/internal/dream/tick")
async def dream_tick(request: Request) -> Dict[str, Any]:
    """cron 心跳入口：仅 127.0.0.1 + 内部 token。

    设备协助解密（compute_kagent_wire）为后续步骤——本 skeleton 先做鉴权 + tick 锁 +
    结构占位，不实际跑加密 agent 的 dream（拿不到 K_agent）。
    """
    client_host = (request.client.host if request.client else "") or ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="internal endpoint: localhost only")
    expected = (os.getenv("FLOPS_DREAM_INTERNAL_TOKEN") or "").strip()
    got = (request.headers.get("X-Internal-Dream-Token", "") or "").strip()
    if not expected or got != expected:
        raise HTTPException(status_code=403, detail="bad internal token")
    if not dream_enabled():
        return {"ok": True, "note": "dream disabled", "ran": []}
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")

    if not r.set("dream:tick:lock", "1", nx=True, ex=_DREAM_TICK_LOCK_TTL):
        return {"ok": True, "note": "another tick holds the lock; skip", "ran": []}
    try:
        # TODO(next step): _users_with_online_executors() → agents → 设备协助拿 K_agent → run_dream。
        # 设备协助 WS 消息类型 compute_kagent_wire 尚未接线，故此处暂不跑加密 agent。
        return {
            "ok": True,
            "note": "tick skeleton; device-assist (compute_kagent_wire) not wired yet",
            "ran": [],
        }
    finally:
        try:
            r.delete("dream:tick:lock")
        except Exception:
            pass


__all__ = ["router"]

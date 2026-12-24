"""Grok dispatch using existing conversation storage, RunPool and notification records."""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, cast

from fastapi import HTTPException
from redis.exceptions import WatchError
from flops_agent import Query, Runtime
from flops_agent.crypto import aes_gcm_encrypt
import base64

from agent.crypto_system.crypto_context import get_active_kconv
from agent.llm_system import x_research
from . import cloud_background
from .store import (create_empty_conversation, patch_conversation_root_meta, encrypted_meta_sentinel,
                    list_subagent_sessions, upsert_subagent_session,
                    subagent_session_key, SUBAGENT_SESSION_TTL_SECONDS, add_encrypted_child_of_parent)
from .x_research_runner import ResearchTurn, XResearchRun, XResearchRunner, previous_options


@dataclass
class ResearchServices:
    runtime: Runtime
    redis: Any
    serialize: Callable[[Any], str]
    resolve_key: Callable[[str, str, str, dict[str, Any], str], bytes | None]
    store_child_key: Callable[[str, str, bytes, str, bytes], bool]
    stash_parent: Callable[[str, str], bool]
    publish: Callable[[str], Awaitable[None]]
    child_spawned: Callable[[str, str, str], Awaitable[None]]
    read_conversation: Callable[..., Awaitable[dict[str, Any]]]


def _meta(r: Any, user: str, cid: str) -> dict[str, Any]:
    value: Any = json.loads(r.get(f"conversation:{user}:{cid}") or "{}")
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _claim(r: Any, user: str, cid: str, run_id: str, request_id: str, fingerprint: str,
           legacy_fingerprint: str) -> dict[str, Any] | None:
    key = subagent_session_key(user, cid)
    with r.pipeline() as pipe:
        while True:
            try:
                pipe.watch(key)
                rec: dict[str, Any] = json.loads(pipe.get(key) or "{}")
                deliveries: dict[str, Any] = rec.get("x_research_deliveries") or {}
                prior = deliveries.get(request_id)
                if prior:
                    if prior.get("fingerprint") not in (fingerprint, legacy_fingerprint):
                        raise HTTPException(409, "相同 message_id 的正文或选项不同，请使用新的 message_id。")
                    if prior.get("state") != "accepted":
                        raise HTTPException(409, "research_dispatch_unknown：原请求派发状态未确认，请查询原会话，不要重投。")
                    return {"run_id": prior["run_id"], "deduped": True}
                claim: dict[str, Any] = rec.get("x_research_claim") or {}
                # A writer ends only through settlement/recovery, never by an old
                # research deadline. The durable marker also guards registry expiry.
                if claim.get("run_id") or _meta(r, user, cid).get("x_research_execution_status") == "running":
                    raise HTTPException(409, "subagent_session_busy：同一研究仍在执行，请先查询状态，不要重投。")
                deliveries[request_id] = {"run_id": run_id, "fingerprint": fingerprint, "state": "pending"}
                rec.update(x_research_claim={"run_id": run_id},
                           x_research_deliveries=deliveries)
                pipe.multi()
                pipe.set(key, json.dumps(rec))
                pipe.execute()
                return None
            except WatchError:
                continue


def release_claim(r: Any, user: str, cid: str, run_id: str, *, abandon: bool = False) -> None:
    key = subagent_session_key(user, cid)
    with r.pipeline() as pipe:
        while True:
            try:
                pipe.watch(key)
                rec: dict[str, Any] = json.loads(pipe.get(key) or "{}")
                claim: dict[str, Any] = rec.get("x_research_claim") or {}
                if claim.get("run_id") != run_id:
                    return
                rec.pop("x_research_claim", None)
                if abandon:
                    deliveries: dict[str, Any] = rec.get("x_research_deliveries") or {}
                    rec["x_research_deliveries"] = {k: v for k, v in deliveries.items() if v.get("run_id") != run_id}
                pipe.multi()
                pipe.set(key, json.dumps(rec), ex=SUBAGENT_SESSION_TTL_SECONDS)
                pipe.execute()
                return
            except WatchError:
                continue


def _accept(r: Any, user: str, cid: str, request_id: str, run_id: str) -> None:
    key = subagent_session_key(user, cid)
    with r.pipeline() as pipe:
        while True:
            try:
                pipe.watch(key)
                rec: dict[str, Any] = json.loads(pipe.get(key) or "{}")
                rec["x_research_deliveries"][request_id].update(state="accepted", run_id=run_id)
                pipe.multi()
                pipe.set(key, json.dumps(rec), ex=None if rec.get("x_research_claim") else SUBAGENT_SESSION_TTL_SECONDS)
                pipe.execute()
                return
            except WatchError:
                continue


def _response(cid: str, track: str, run_id: str, *, deduped: bool = False) -> dict[str, Any]:
    return {"success": True, "agent_type": "grok", "purpose": "x_research", "session_id": cid,
            "child_conversation_id": cid, "track": track, "status": "spawned", "run_id": run_id,
            "delivery": {"status": "accepted"}, "deduped": deduped,
            "authorization": "not_required", "authorized_at": None,
            "note": ("原请求已接受，未重复发送付费研究。" if deduped else "已异步启动 Grok X 研究。") +
                    ("完成后通知本对话。" if track == "notify" else "可用 subagent_get_session 查询。")}


async def execute(function_name: str, arguments: dict[str, Any], *, user_id: str, parent_id: str,
                  services: ResearchServices, message_id: str = "") -> dict[str, Any]:
    try:
        return await _execute(function_name, arguments, user_id=user_id, parent_id=parent_id,
                              services=services, message_id=message_id)
    except HTTPException as exc:
        return {"success": False, "agent_type": "grok", "purpose": "x_research", "tool_name": function_name,
                "error": str(exc.detail), "error_code": "subagent_session_busy" if exc.status_code == 409 and "busy" in str(exc.detail)
                else "research_not_available" if exc.status_code == 403 else "invalid_arguments",
                "delivery": {"status": "unknown" if "research_dispatch_unknown" in str(exc.detail) else "not_delivered"}}
    except Exception:
        # Storage/key errors never disclose original exception text or trigger a retry.
        return {"success": False, "agent_type": "grok", "tool_name": function_name,
                "error_code": "research_dispatch_unknown", "delivery": {"status": "unknown"},
                "error": "研究未能确认启动。请查询原会话状态，不要更换 message_id 盲目重投；检查设置中的 Grok / xAI 配置。"}


async def _execute(function_name: str, arguments: dict[str, Any], *, user_id: str, parent_id: str,
                   services: ResearchServices, message_id: str) -> dict[str, Any]:
    r, runtime = services.redis, services.runtime
    database = runtime.database
    if database is None:
        raise RuntimeError("Research requires persistent storage")
    if r is None or not user_id or not parent_id:
        raise HTTPException(400, "缺少有效的研究发起会话。")
    parent = _meta(r, user_id, parent_id)
    if not parent:
        raise HTTPException(404, "发起会话不存在。")
    # Also protect direct callers of this product service, before identity hashing.
    a = {k: v for k, v in arguments.items() if k not in ("executor", "device_id", "cwd")}
    if function_name == "subagent_list_models":
        config = x_research.get_config(user_id)
        return {"success": True, "agent_type": "grok", "device_id": None, "status": "ok",
                "models": [{"id": config["model"], "display_name": "Grok 4.7 · X 研究", "is_default": True}] if config["enabled"] else [],
                "source": {"kind": "user X research binding", "entitlement_verified": False},
                "note": "仅限 X 研究；尚未验证真实推理。" if config["enabled"] else "请打开 " + x_research.SETTINGS_PATH}
    if function_name == "subagent_find_sessions":
        recs = list_subagent_sessions(r, user_id, kind="grok", running=True if a.get("running") is True else None,
                                      limit=max(1, min(100, int(a.get("limit") or 20))))
        keyword = str(a.get("keyword") or "").casefold()
        sessions: list[dict[str, Any]] = []
        for rec in recs:
            if not _meta(r, user_id, str(rec["session_id"])):
                continue
            if keyword and keyword not in str(rec.get("title") or "").casefold():
                continue
            sessions.append({k: rec.get(k) for k in ("session_id", "title", "title_source", "status", "track", "updated_at", "encrypted")})
        return {"success": True, "agent_type": "grok", "sessions": sessions, "total": len(sessions)}

    starting = function_name == "subagent_start"
    request_id = str(a.get("message_id") or message_id or uuid.uuid4().hex)
    if len(request_id) > 256:
        raise HTTPException(400, "message_id 过长。")
    cid = uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(["flops-x-research", user_id, parent_id, request_id])).hex if starting else str(a.get("session_id") or "")
    meta = _meta(r, user_id, cid)
    if not starting and (meta.get("subagent_kind") != "grok" or meta.get("purpose") != "x_research"):
        raise HTTPException(404, "本人的 X 研究会话不存在；不能把普通对话当作 Grok 研究续接。")
    if meta and meta.get("subagent_kind") != "grok":
        raise HTTPException(409, "会话类型不匹配。")
    key = services.resolve_key(user_id, parent_id, cid, meta, "read" if function_name == "subagent_get_session" else "send") if meta.get("encrypted") else None
    if meta.get("encrypted") and key is None:
        raise HTTPException(403, "缺少研究会话的解密凭据，请在已解锁的原发起对话中读取或继续。")

    if function_name == "subagent_get_session":
        result = await services.read_conversation(user_id=user_id, requester_conversation_id=parent_id,
            target=cid, limit=max(1, min(200, int(a.get("limit") or 20))), include_full_messages=True,
            reason="读取 X 研究结果", resume_no_new_request=bool(a.get("__resume_no_new_request")))
        # Keep main-agent reads concise, with structured citations from the authorized display projection.
        sources: dict[str, dict[str, Any]] = {}
        for message in cast(list[dict[str, Any]], result.pop("messages_full", [])):
            metadata: dict[str, Any] = message.get("metadata") or {}
            for activity in cast(list[dict[str, Any]], metadata.get("responses_display") or []):
                for source in cast(list[dict[str, Any]], activity.get("citations") or []):
                    if source.get("url"):
                        sources[str(source["url"])] = source
        result["research_sources"] = list(sources.values())
        result.update(agent_type="grok", purpose="x_research", session_id=cid,
                      execution_status=meta.get("x_research_execution_status", "unknown"),
                      research_usage=meta.get("x_research_last_usage"), search_performed=meta.get("x_research_search_performed", False))
        return result
    if function_name == "subagent_stop":
        run = runtime.runs.find(cid)
        if run is not None and not run.done:
            await run.stop()
            if run.task is not None:
                # Runtime writes its durable marker before entering Runner.drive's finally.
                # During that preparation preserve the cooperative stop flag; never orphan a writer.
                for _ in range(20):
                    if run.task.done() or (isinstance(run, XResearchRun) and run.research_entered):
                        break
                    await asyncio.wait({run.task}, timeout=0.05)
                if isinstance(run, XResearchRun) and run.research_entered and not run.task.done():
                    run.task.cancel()
                    await asyncio.gather(run.task, return_exceptions=True)
        else:
            # Existing cross-process stop seam; never infer an upstream cancellation.
            if runtime.run_store is not None:
                rid = str(meta.get("active_chat_v2_run_id") or "")
                if rid:
                    runtime.run_store.request_stop(rid)
        return {"success": True, "agent_type": "grok", "session_id": cid, "local_status": "stop_requested",
                "upstream_cancel_status": "unconfirmed", "cost_status": "unknown" if meta.get("x_research_execution_status") == "running" else cast(dict[str, Any], meta.get("x_research_last_usage") or {}).get("cost_status", "unknown"),
                "note": "已请求停止本地研究；上游是否停止及最终费用尚不能确认。"}
    if function_name not in ("subagent_start", "subagent_continue"):
        raise HTTPException(400, "未知 X 研究操作。")
    if a.get("track") not in ("notify", "none"):
        raise HTTPException(400, "Grok 仅支持 track=notify/none，每次必须指定。")
    if any(a.get(k) for k in ("agent_id", "image_urls", "force")):
        raise HTTPException(400, "Grok 是云端 X 研究，不接受身份、附件或 force 参数。")
    if not starting and "title" in a:
        raise HTTPException(400, "续接请使用 update_title。")
    prompt = a.get("prompt")
    title = a.get("title" if starting else "update_title")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 50000:
        raise HTTPException(400, "研究问题须为非空文本，最多 50000 字符。")
    if (starting or title is not None) and (not isinstance(title, str) or not title.strip() or len(title) > 500):
        raise HTTPException(400, "标题须为非空文本，最多 500 字符。")
    config = x_research.require_enabled(user_id, str(a["model"]) if a.get("model") else None)
    if meta and meta.get("model") != config["model"]:
        raise HTTPException(403, "研究模型绑定不匹配。")
    track = str(a["track"])
    identity = {k: v for k, v in a.items() if k not in ("message_id", "__resume_no_new_request")}
    legacy_fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    # Ignored compatibility limits do not change the identity of a new delivery.
    fingerprint = hashlib.sha256(json.dumps({k: v for k, v in identity.items() if k not in ("research_limits", "timeout_seconds", "stream_idle_timeout_seconds")},
                                           sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    run_id = uuid.uuid4().hex
    duplicate = _claim(r, user_id, cid, run_id, request_id, fingerprint, legacy_fingerprint)
    if duplicate:
        return _response(cid, track, duplicate["run_id"], deduped=True)
    started = False
    try:
        if starting and not meta:
            parent_key = get_active_kconv() if parent.get("encrypted") else None
            if parent.get("encrypted") and parent_key is None:
                raise HTTPException(403, "加密父会话未解锁，不能创建明文研究作为降级。")
            key = secrets.token_bytes(32) if parent_key else None
            now = datetime.now(timezone.utc).isoformat()
            meta = cast(dict[str, Any], {"id": cid, "user_id": user_id, "title": title, "title_source": "grok.research.explicit", "title_user_set": True,
                    "created_at": now, "updated_at": now, "opened_tool_packages": [], "model": config["model"],
                    "purpose": "x_research", "subagent_kind": "grok", "subagent_track": track,
                    "subagent_spawner_conversation_id": parent_id, "x_research_execution_status": "accepted"})
            if key is not None and parent_key is not None:
                meta.update(encrypted=True, k_conv_source="parent_meta", k_conv_parent=parent_id,
                            title=encrypted_meta_sentinel("title"),
                            title_ciphertext=base64.b64encode(aes_gcm_encrypt(json.dumps(title, ensure_ascii=False).encode(), key)).decode())
                if not services.store_child_key(user_id, parent_id, parent_key, cid, key):
                    raise HTTPException(503, "保存加密研究密钥失败，未启动研究。")
            create_empty_conversation(r, user_id, cid, meta)
            r.sadd(f"conversations:{user_id}", cid)
            if key is not None:
                add_encrypted_child_of_parent(r, user_id, parent_id, cid)
                await services.child_spawned(user_id, parent_id, cid)
        active = runtime.runs.find(cid)
        if active is not None and not active.done:
            raise HTTPException(409, "subagent_session_busy：同一研究仍在执行。")
        keys = {"k_conv": key}
        session = await runtime.load_session(cid, owner_id=user_id, keys=keys, create_if_missing=False)
        if session is None:
            raise HTTPException(404, "研究会话不存在。")
        # Canonical history retains the idempotency evidence after the registry's TTL expires.
        for message in session.messages:
            marker: dict[str, Any] = message.get("metadata") or {}
            if marker.get("x_research_request_id") == request_id:
                if marker.get("x_research_fingerprint") not in (fingerprint, legacy_fingerprint):
                    raise HTTPException(409, "message_id 已用于不同输入。")
                _accept(r, user_id, cid, request_id, str(message.get("run_id") or ""))
                release_claim(r, user_id, cid, run_id)
                return _response(cid, track, str(message.get("run_id") or ""), deduped=True)
        previous = previous_options(session.messages, user_id=user_id, model=config["model"], k_conv=key)
        options = x_research.search_options(a.get("search_options"), previous)
        if title is not None and not starting:
            await runtime.patch_session_meta(
                session,
                {"title": title, "title_source": "grok.research.explicit", "title_user_set": True},
                keys=keys,
            )
        patch_conversation_root_meta(r, f"conversation:{user_id}:{cid}",
            {"subagent_track": track, "subagent_spawner_conversation_id": parent_id, "x_research_execution_status": "running", "x_research_last_usage": {"cost_status": "unknown"}, "x_research_search_performed": False})
        session.meta.update(subagent_track=track, subagent_spawner_conversation_id=parent_id)
        upsert_subagent_session(r, user_id, cid, {"kind": "grok", "purpose": "x_research", "status": "running", "track": track,
            "spawner_conversation_id": parent_id, "child_conversation_id": cid, "encrypted": bool(meta.get("encrypted")),
            "title": "" if meta.get("encrypted") else str(title or meta.get("title") or ""), "title_source": "grok.research.explicit"})
        cloud_background.begin_wait(r, user_id, cid, parent_id, track, kind="grok")
        services.stash_parent(cid, parent_id)
        derived = runtime.with_overrides(runner=XResearchRunner, run_class=XResearchRun, agent=None, tools=[], llm_stream_retry=None,
                                        rescue_silent_reply=False)
        turn = ResearchTurn(config["model"], request_id, fingerprint, options, services.serialize,
                            lambda: release_claim(r, user_id, cid, run_id))
        run = derived.start(session, Query.text(prompt), run_id=run_id, keys=keys, context=turn)
        started = True
        _accept(r, user_id, cid, request_id, run_id)
        # Product aliases used by existing stream/abort endpoints.
        if hasattr(run, "user_id"):
            cast(Any, run).user_id = user_id
            cast(Any, run).conversation_id = cid
    except BaseException:
        if not started:
            release_claim(r, user_id, cid, run_id, abandon=True)
        raise
    await services.publish(user_id)
    return {**_response(cid, track, run_id), "title": title or (None if meta.get("encrypted") else meta.get("title")),
            "title_source": "grok.research.explicit"}

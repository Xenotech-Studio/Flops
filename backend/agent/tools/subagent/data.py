"""Atomic Codex turn receipts and notification deduplication in the existing store.

Each accepted tool invocation is a subscription. Different invocations can share
one native turn; only the notification is deduplicated per receiving conversation.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Optional, cast

from flops_agent.crypto.aes import aes_gcm_encrypt


_RECORD = """
local new = cjson.decode(ARGV[1])
redis.call('SET', KEYS[8], ARGV[6], 'EX', 604800)
local assoc = cjson.decode(redis.call('GET', KEYS[2]) or '{}')
local current = cjson.decode(redis.call('GET', KEYS[1]) or '{}')
local current_terminal = current.status == 'done' or current.status == 'failed'
local same_finished_turn = current.turn_id == new.turn_id and current_terminal
local function is_provisional(record)
  return record.claude_control and (
      (type(record.turn_id) == 'string' and string.sub(record.turn_id, 1, 14) == 'claude-queued-')
      or (record.delivery and record.delivery.status ~= 'accepted'))
end

local function missing(value)
  return value == nil or value == cjson.null or value == ''
      or (type(value) == 'table' and next(value) == nil)
end

local provisional = is_provisional(new)
local verified_assoc = assoc.delivery and assoc.delivery.status == 'accepted' and not is_provisional(assoc)
local stale_provisional = provisional and verified_assoc
local incoming_finish = ARGV[2] == '1' and not stale_provisional
if new.wake_on_done == nil and assoc.wake_on_done ~= nil then
  new.wake_on_done = assoc.wake_on_done
end
if new.spawner_encrypted == nil and assoc.spawner_encrypted ~= nil then
  new.spawner_encrypted = assoc.spawner_encrypted
end
local is_encrypted = assoc.spawner_encrypted == true or new.spawner_encrypted == true
if is_encrypted then
  new.spawner_encrypted = true
  new.prompt_preview = nil
  new.result_summary = nil
  new.title = nil
  new.title_source = nil
  new.title_update = nil
  new.pending_question = nil
  new.terminal_error = nil
  new.denied_actions = nil
  new.model_discovery = nil
  if not new.shared_dispatch then
    new.cwd = nil
  end
end
local terminal = incoming_finish or assoc.completed == true or same_finished_turn
if same_finished_turn and not incoming_finish then
  new.status = current.status
  new.execution_status = current.execution_status
end

-- A late started event can inherit completion from the session record.
-- Only an actual finish writes result_summary, including an empty summary.
local stored_finish = assoc.completed == true and assoc.result_summary ~= nil
local confirmed_turn = new.claude_control and not provisional and is_provisional(assoc)
    and assoc.turn_id ~= new.turn_id
if incoming_finish and stored_finish and not confirmed_turn then
  if assoc.turn_id == new.turn_id and assoc.status == new.status
      and assoc.execution_status == new.execution_status then
    for key, value in pairs(new) do
      if missing(assoc[key]) and not missing(value) then assoc[key] = value end
    end
    if not verified_assoc and new.delivery and new.delivery.status == 'accepted' then
      assoc.delivery = new.delivery
    end
    redis.call('SET', KEYS[2], cjson.encode(assoc), 'EX', 604800)
  end
elseif (not assoc.completed and not stale_provisional) or incoming_finish or confirmed_turn then
  if confirmed_turn and not incoming_finish then terminal = same_finished_turn end
  assoc = new
  assoc.completed = terminal
  if terminal then assoc.completion_status = new.status end
  redis.call('SET', KEYS[2], cjson.encode(assoc), 'EX', 604800)
end
local incoming_sequence = tonumber(new.turn_sequence) or 0
local current_sequence = tonumber(current.turn_sequence) or -1
local provisional_can_update = not provisional or current.turn_id == new.turn_id or
    (not current.turn_id and not terminal)
if (not assoc.completed or assoc.turn_id == new.turn_id) and provisional_can_update and (incoming_sequence > current_sequence or
   (incoming_sequence == current_sequence and
    (not current_terminal or same_finished_turn or (not new.claude_control and terminal) or (is_provisional(current) and not provisional)))) then
  local source = new
  if assoc.completed then source = assoc end
  if new.claude_control then
    if current.turn_id ~= source.turn_id then
      current.pending_question = nil
      current.result_summary = nil
      current.completion_status = nil
      current.terminal_error = nil
      current.model_discovery = nil
    elseif ARGV[2] == '1' and source.status == 'done' then
      -- A successful finish can also replace an already polluted running row.
      current.terminal_error = nil
      current.model_discovery = nil
    end
  elseif current.turn_id ~= source.turn_id and source.subscription_quota == nil then
    current.subscription_quota = nil
  end
  for k,v in pairs(source) do current[k] = v end
  if is_encrypted then
    current.spawner_encrypted = true
    current.prompt_preview = nil
    current.result_summary = nil
    current.title = nil
    current.title_source = nil
    current.title_update = nil
    current.pending_question = nil
    current.terminal_error = nil
    current.denied_actions = nil
    current.model_discovery = nil
    if not new.shared_dispatch then
      current.cwd = nil
    end
  end
  current.session_id = new.session_id
  redis.call('SET', KEYS[1], cjson.encode(current), 'EX', 2592000)
end
redis.call('SADD', KEYS[3], new.session_id)
redis.call('EXPIRE', KEYS[3], 2592000)
if terminal then
  redis.call('SREM', KEYS[4], new.task_id)
  redis.call('SREM', KEYS[5], ARGV[3])
elseif new.background then
  redis.call('SADD', KEYS[4], new.task_id)
  redis.call('EXPIRE', KEYS[4], 86400)
  redis.call('SADD', KEYS[5], ARGV[3])
  redis.call('EXPIRE', KEYS[5], 86400)
end
-- A provisional finish settles the local task, but cannot attest to the
-- native turn's outcome. Even transcript evidence only confirms delivery.
local matches_finish = incoming_finish and not provisional and assoc.turn_id == new.turn_id
    and assoc.status == new.status and assoc.execution_status == new.execution_status
local notify = matches_finish and new.track == 'notify'
local wake_on_done = assoc.wake_on_done ~= false and new.wake_on_done ~= false
local queued = 0
if notify or (matches_finish and ARGV[5] == '1') then
  if redis.call('SET', KEYS[6], '1', 'NX', 'EX', 604800) then
    local notif_raw = ARGV[4]
    if (not wake_on_done) or is_encrypted then
      local ok_dec, notif_obj = pcall(cjson.decode, notif_raw)
      if ok_dec and type(notif_obj) == 'table' then
        if not wake_on_done then
          notif_obj.wake = false
        end
        if is_encrypted then
          notif_obj.summary = nil
          notif_obj.title = nil
          notif_obj.title_source = nil
          notif_obj.terminal_error = nil
          notif_obj.pending_question = nil
          notif_obj.model_discovery = nil
          notif_obj.prompt_preview = nil
          notif_obj.encrypted_content_only = true
          if notif_obj._encrypted_fields_ciphertext == nil then
            notif_obj.encrypted = true
          end
        end
        notif_raw = cjson.encode(notif_obj)
      end
    end
    redis.call('RPUSH', KEYS[7], notif_raw)
    redis.call('PERSIST', KEYS[7])
    queued = 1
  end
end
return {terminal and 1 or 0, queued, notify and 1 or 0, wake_on_done and 1 or 0}
"""


def record_codex_receipt(
    r: Any,
    user_id: str,
    device_id: str,
    conversation_id: str,
    data: dict[str, Any],
    *,
    finished: bool = False,
    encrypted: bool = False,
    k_conv: Optional[bytes] = None,
    shared: bool = False,
) -> dict[str, bool]:
    """Raise on storage failure: callers MUST NOT ACK before this commits.

    Also records Claude stream-writer receipts (``claude_control``): same turn
    semantics, one completion notification per native turn.
    """
    from agent.conversation_system.store import subagent_background_id
    from .quota import sanitize_codex_subscription_quota
    kind = "claude" if data.get("claude_control") else "codex"
    sid, tid, task = (str(data.get(k) or "") for k in ("session_id", "turn_id", "task_id"))
    if not all((user_id, device_id, conversation_id, sid, tid, task)):
        raise ValueError(f"{kind} receipt lacks routing/turn identity")
    status = str(data.get("execution_status") or "running")
    finished = finished or status in ("completed", "failed", "interrupted")
    ok = (
        status == "completed"
        and data.get("agent_ok") is not False
        and data.get("ok") is not False
        and not (isinstance(data.get("terminal_error"), dict) and bool(data.get("terminal_error")))
    )
    state = ("done" if ok else "failed") if finished else "running"
    now = datetime.now(timezone.utc).isoformat()
    quota = sanitize_codex_subscription_quota(data.get("subscription_quota")) if kind == "codex" else None
    is_encrypted = bool(encrypted or data.get("spawner_encrypted"))
    record: dict[str, Any] = {k: data[k] for k in (
        "turn_sequence", "message_id", "message_ids", "delivery", "terminal_error", "model_discovery",
        "title", "title_source", "title_update", "prompt_preview", "model", "requested_model", "origin_device_id",
        "pending_question", "exit_code", "wake_on_done", "spawner_encrypted",
    ) if k in data}
    if data.get("subagent_wake_on_done") is False:
        record["wake_on_done"] = False
    if is_encrypted:
        record["spawner_encrypted"] = True
        for _sk in ("prompt_preview", "result_summary", "title", "title_source", "title_update",
                    "pending_question", "terminal_error", "denied_actions", "model_discovery"):
            record.pop(_sk, None)
    if shared:
        record["shared_dispatch"] = True
    if quota is not None:
        record["subscription_quota"] = quota
    record.update({"kind": kind, f"{kind}_control": True}, session_id=sid, turn_id=tid, task_id=task,
        device_id=device_id, spawner_conversation_id=conversation_id,
        track=data.get("subagent_track") or data.get("track") or "sync",
        background=bool(data.get("background", data.get("subagent_track") in ("notify", "none"))),
        status=state, execution_status=status, updated_at=now,
        cwd="" if (is_encrypted and not shared) else (data.get("agent_cwd") or data.get("cwd") or ""))
    raw_result_summary = str(data.get("result_text") or data.get("stdout") or data.get("log_tail") or "")[-4000:] if finished else ""
    if finished and not is_encrypted:
        record["result_summary"] = raw_result_summary
    notification: dict[str, Any] = {
        "kind": "subagent_done", "subagent_kind": kind, "session_id": sid,
        **({"device_id": device_id} if device_id else {}),
        "task_id": task, "turn_id": tid, "message_ids": data.get("message_ids") or [data.get("message_id")],
        "status": state, "agent_ok": ok, "exit_code": data.get("exit_code"), "observed_at": now,
        **({"subscription_quota": quota} if quota is not None else {}),
        **{k: data[k] for k in ("origin_attribution", "delivery") if k in data},
    }
    if is_encrypted:
        notification["encrypted_content_only"] = True
        sensitive: dict[str, Any] = {}
        if raw_result_summary:
            sensitive["summary"] = raw_result_summary[-4000:]
        if data.get("title"):
            sensitive["title"] = str(data.get("title") or "")
        if data.get("title_source"):
            sensitive["title_source"] = data.get("title_source")
        for _k in ("error_code", "terminal_error", "model_discovery", "pending_question"):
            if data.get(_k):
                sensitive[_k] = data[_k]
        if k_conv is not None and len(k_conv) == 32 and sensitive:
            sealed = base64.b64encode(
                aes_gcm_encrypt(json.dumps(sensitive, ensure_ascii=False).encode("utf-8"), k_conv)
            ).decode("ascii")
            notification["_encrypted_fields_ciphertext"] = sealed
        else:
            notification["encrypted"] = True
    else:
        _dev_name = str(data.get("device_name") or "").strip()
        notification.update({
            "summary": raw_result_summary[-400:],
            "title": str(data.get("title") or ""),
            "title_source": data.get("title_source"),
            **({"device_name": _dev_name} if _dev_name else {}),
            **{k: data[k] for k in ("error_code", "terminal_error", "model_discovery", "pending_question") if data.get(k)},
        })
    notice_id = hashlib.sha256(json.dumps([user_id, device_id, sid, tid, conversation_id]).encode()).hexdigest()
    notification["notification_id"] = notice_id
    terminal_error = data.get("terminal_error")
    user_interrupted = (status == "interrupted" and data.get("agent_ok") is False
                        and data.get("exit_code") not in (None, 0) and isinstance(terminal_error, dict)
                        and cast(dict[str, Any], terminal_error).get("code") == "user_interrupted")
    terminal, queued, notify, wake_flag = r.eval(_RECORD, 8,
        f"subagent_session:{user_id}:{sid}", f"subagent_task:{user_id}:{task}", f"subagent_sessions:{user_id}",
        f"running_bg_tasks:{user_id}:{conversation_id}", f"running_bg_tasks_by_device:{user_id}:{device_id}",
        f"codex_done:{notice_id}",
        f"pending_task_events:{user_id}:{conversation_id}", f"background_task_identity:{user_id}:{task}",
        json.dumps(record, ensure_ascii=False),
        "1" if finished else "0", f"{conversation_id}|{task}", json.dumps(notification, ensure_ascii=False),
        "1" if user_interrupted else "0", subagent_background_id(device_id, conversation_id, kind, sid))
    return {
        "finished": bool(terminal),
        "notification_queued": bool(queued),
        "should_notify": bool(notify),
        "wake_on_done": bool(wake_flag),
    }

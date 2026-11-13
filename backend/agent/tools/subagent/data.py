"""Atomic Codex turn receipts and notification deduplication in the existing store.

Each accepted tool invocation is a subscription. Different invocations can share
one native turn; only the notification is deduplicated per receiving conversation.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any


_RECORD = """
local new = cjson.decode(ARGV[1])
local assoc = cjson.decode(redis.call('GET', KEYS[2]) or '{}')
local current = cjson.decode(redis.call('GET', KEYS[1]) or '{}')
local current_terminal = current.status == 'done' or current.status == 'failed'
local same_finished_turn = current.turn_id == new.turn_id and current_terminal
local terminal = ARGV[2] == '1' or assoc.completed == true or same_finished_turn
if same_finished_turn and ARGV[2] ~= '1' then
  new.status = current.status
  new.execution_status = current.execution_status
end
if not assoc.completed or ARGV[2] == '1' then
  assoc = new
  assoc.completed = terminal
  if terminal then assoc.completion_status = new.status end
  redis.call('SET', KEYS[2], cjson.encode(assoc), 'EX', 604800)
end
local incoming_sequence = tonumber(new.turn_sequence) or 0
local current_sequence = tonumber(current.turn_sequence) or -1
if incoming_sequence > current_sequence or
   (incoming_sequence == current_sequence and (not current_terminal or terminal)) then
  local source = new
  if assoc.completed then source = assoc end
  for k,v in pairs(source) do current[k] = v end
  current.session_id = new.session_id
  redis.call('SET', KEYS[1], cjson.encode(current), 'EX', 2592000)
end
redis.call('SADD', KEYS[3], new.session_id)
redis.call('EXPIRE', KEYS[3], 2592000)
if terminal then
  redis.call('SREM', KEYS[4], new.task_id)
  redis.call('SREM', KEYS[5], ARGV[3])
  redis.call('SREM', KEYS[6], new.task_id)
elseif new.background then
  redis.call('SADD', KEYS[4], new.task_id)
  redis.call('EXPIRE', KEYS[4], 86400)
  redis.call('SADD', KEYS[5], ARGV[3])
  redis.call('EXPIRE', KEYS[5], 86400)
  redis.call('SADD', KEYS[6], new.task_id)
  redis.call('EXPIRE', KEYS[6], 2592000)
end
local queued = 0
if ARGV[2] == '1' and new.track == 'notify' then
  if redis.call('SET', KEYS[7], '1', 'NX', 'EX', 604800) then
    redis.call('RPUSH', KEYS[8], ARGV[4])
    redis.call('EXPIRE', KEYS[8], 604800)
    queued = 1
  end
end
return {terminal and 1 or 0, queued}
"""


def record_codex_receipt(r: Any, user_id: str, device_id: str, conversation_id: str,
                         data: dict[str, Any], *, finished: bool = False) -> dict[str, bool]:
    """Raise on storage failure: callers MUST NOT ACK before this commits."""
    sid, tid, task = (str(data.get(k) or "") for k in ("session_id", "turn_id", "task_id"))
    if not all((user_id, device_id, conversation_id, sid, tid, task)):
        raise ValueError("Codex receipt lacks routing/turn identity")
    status = str(data.get("execution_status") or "running")
    finished = finished or status in ("completed", "failed", "interrupted")
    ok = status == "completed" and data.get("agent_ok") is not False and data.get("ok") is not False
    state = ("done" if ok else "failed") if finished else "running"
    now = datetime.now(timezone.utc).isoformat()
    record: dict[str, Any] = {k: data[k] for k in (
        "turn_sequence", "message_id", "message_ids", "delivery", "terminal_error", "model_discovery",
        "title", "title_source", "title_update", "prompt_preview", "model", "requested_model", "origin_device_id",
    ) if k in data}
    record.update(kind="codex", codex_control=True, session_id=sid, turn_id=tid, task_id=task,
        device_id=device_id, spawner_conversation_id=conversation_id,
        track=data.get("subagent_track") or data.get("track") or "sync",
        background=bool(data.get("background", data.get("subagent_track") in ("notify", "none"))),
        status=state, execution_status=status, updated_at=now, cwd=data.get("agent_cwd") or data.get("cwd") or "")
    if finished:
        record["result_summary"] = str(data.get("result_text") or data.get("stdout") or data.get("log_tail") or "")[-4000:]
    notification = {"kind": "subagent_done", "subagent_kind": "codex", "session_id": sid,
        "task_id": task, "turn_id": tid, "message_ids": data.get("message_ids") or [data.get("message_id")],
        "summary": str(record.get("result_summary") or "")[-400:], "title": str(data.get("title") or ""), "title_source": data.get("title_source"),
        "status": state, "agent_ok": ok, "exit_code": data.get("exit_code"), "observed_at": now,
        **{k: data[k] for k in ("terminal_error", "model_discovery", "origin_attribution") if k in data}}
    notice_id = hashlib.sha256(json.dumps([user_id, device_id, sid, tid, conversation_id]).encode()).hexdigest()
    terminal, queued = r.eval(_RECORD, 8,
        f"subagent_session:{user_id}:{sid}", f"subagent_task:{user_id}:{task}", f"subagent_sessions:{user_id}",
        f"running_bg_tasks:{user_id}:{conversation_id}", f"running_bg_tasks_by_device:{user_id}:{device_id}",
        f"subagent_session_tasks:{user_id}:{sid}", f"codex_done:{notice_id}",
        f"pending_task_events:{user_id}:{conversation_id}", json.dumps(record, ensure_ascii=False),
        "1" if finished else "0", f"{conversation_id}|{task}", json.dumps(notification, ensure_ascii=False))
    return {"finished": bool(terminal), "notification_queued": bool(queued)}

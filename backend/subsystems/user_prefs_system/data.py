"""用户 Pin 的原子持久化；整桶和 seq 在同一 Redis 脚本中提交。"""
import json
from typing import Any, Dict, List, cast

# 操作基于 Redis 当前列表执行，避免并发客户端的旧快照覆盖彼此。
_PIN_PATCH = r"""
local raw = redis.call('GET', KEYS[1])
local state = raw and cjson.decode(raw) or {conversation_ids={}, seq=0}
local ids = state.conversation_ids
local collapsed = state.collapsed_ids
local function uncollapse(id)
  if collapsed then
    for i = #collapsed, 1, -1 do
      if collapsed[i] == id then table.remove(collapsed, i) end
    end
  end
end
local ops = cjson.decode(ARGV[1])
local function index(id)
  for i, v in ipairs(ids) do if v == id then return i end end
end
local function insert(op)
  local at = index(op.anchor_id)
  if at then
    table.insert(ids, at + (op.after and 1 or 0), op.id)
  elseif op.start then table.insert(ids, 1, op.id)
  else table.insert(ids, op.id) end
end
for _, op in ipairs(ops) do
  if op.op == 'initialize' then
    if not raw then
      ids = {}
      for _, id in ipairs(op.conversation_ids) do
        if not index(id) and redis.call('EXISTS', ARGV[2] .. id) == 1 then table.insert(ids, id) end
      end
    end
  elseif op.op == 'initialize_collapsed' then
    if not collapsed then collapsed = op.collapsed_ids end
  elseif op.op == 'set_collapsed' then
    collapsed = collapsed or {}
    uncollapse(op.id)
    if op.collapsed and index(op.id) then table.insert(collapsed, op.id) end
  elseif op.op == 'add' then
    if not index(op.id) and redis.call('EXISTS', ARGV[2] .. op.id) == 1 then insert(op) end
  elseif op.op == 'remove' then
    local at = index(op.id)
    if at then table.remove(ids, at) end
    uncollapse(op.id)
  elseif op.op == 'move' then
    local at = index(op.id)
    if at and (not op.anchor_id or index(op.anchor_id)) and op.id ~= op.anchor_id then
      table.remove(ids, at)
      insert(op)
    end
  end
  raw = true
end
-- 删除对话后的清理也走同一原子路径。
for i = #ids, 1, -1 do
  if redis.call('EXISTS', ARGV[2] .. ids[i]) == 0 then table.remove(ids, i) end
end
if collapsed then
  local clean = {}
  for _, id in ipairs(ids) do
    for _, cid in ipairs(collapsed) do
      if cid == id then table.insert(clean, id); break end
    end
  end
  state.collapsed_ids = clean
end
state.conversation_ids = ids
state.seq = state.seq + 1
local encoded = cjson.encode(state)
redis.call('SET', KEYS[1], encoded)
return encoded
"""


def read_pins(redis: Any, user_id: str) -> Dict[str, Any]:
    raw = redis.get(f"user_conversation_pins:{user_id}")
    if not raw:
        return {"conversation_ids": [], "seq": 0, "initialized": False}
    state = cast(Dict[str, Any], json.loads(raw))
    # Redis Lua cjson encodes an empty table as {}.
    state["conversation_ids"] = state.get("conversation_ids") or []
    if "collapsed_ids" in state:
        state["collapsed_ids"] = state["collapsed_ids"] or []
    return {**state, "initialized": True}


def patch_pins(redis: Any, user_id: str, operations: List[Dict[str, Any]]) -> Dict[str, Any]:
    raw = redis.eval(_PIN_PATCH, 1, f"user_conversation_pins:{user_id}",
                     json.dumps(operations), f"conversation:{user_id}:")
    state = cast(Dict[str, Any], json.loads(raw))
    state["conversation_ids"] = state.get("conversation_ids") or []
    if "collapsed_ids" in state:
        state["collapsed_ids"] = state["collapsed_ids"] or []
    return {**state, "initialized": True}

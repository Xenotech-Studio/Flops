/**
 * 会话级「等待用户回应」（awaiting_user）前端状态纯函数：
 * - 兼容旧服务端（inbox_snapshot 缺 awaiting_user 字段时保留既有状态，不误清）
 * - 兼容服务端快照不完整（awaiting_user 为 null 时保留既有状态，不误清）
 * - 单槽图标优先级：awaiting_user > running > bg_tasks > unread
 */

export function reduceAwaitingUserFromEvent(prev, msg) {
  if (!msg || typeof msg !== 'object') return prev;
  if (msg.type === 'inbox_snapshot') {
    if (
      msg.awaiting_user &&
      typeof msg.awaiting_user === 'object' &&
      !Array.isArray(msg.awaiting_user)
    ) {
      return Object.fromEntries(
        Object.entries(msg.awaiting_user).filter(([, v]) => v === true),
      );
    }
    return prev;
  }
  if (msg.type === 'conversation_awaiting_user' && msg.conversation_id != null) {
    const id = String(msg.conversation_id);
    if (!id) return prev;
    if (msg.awaiting) {
      if (prev[id] === true) return prev;
      return { ...prev, [id]: true };
    }
    if (!(id in prev)) return prev;
    const next = { ...prev };
    delete next[id];
    return next;
  }
  return prev;
}

export function mergeAwaitingUserFromList(prev, conversations) {
  if (!Array.isArray(conversations) || conversations.length === 0) return prev;
  let changed = false;
  const next = { ...prev };
  for (let i = 0; i < conversations.length; i += 1) {
    const c = conversations[i];
    if (!c || typeof c !== 'object') continue;
    if (!Object.prototype.hasOwnProperty.call(c, 'chat_v2_awaiting_user')) continue;
    const id = c.id;
    if (id == null) continue;
    if (c.chat_v2_awaiting_user) {
      if (next[id] !== true) {
        next[id] = true;
        changed = true;
      }
    } else if (id in next) {
      delete next[id];
      changed = true;
    }
  }
  return changed ? next : prev;
}

export function removeConversationFromAwaitingUser(prev, id) {
  const sid = String(id ?? '');
  if (!(id in prev) && !(sid in prev)) return prev;
  const next = { ...prev };
  delete next[id];
  delete next[sid];
  return next;
}

export function resolveConversationRowStatus({
  awaitingUser = false,
  running = false,
  hasBgTasks = false,
  unread = false,
} = {}) {
  if (awaitingUser) return 'awaiting_user';
  if (running) return 'running';
  if (hasBgTasks) return 'bg_tasks';
  if (unread) return 'unread';
  return null;
}

/**
 * Web 端手动标未读的当前会话保护纯逻辑（Chat.jsx / ConversationList.jsx / 单测共用）。
 *
 * 规则：
 *  - 当前正打开的对话被手动标未读（本端点击或跨端 SSE reason="manual"）时进入保护集；
 *  - 保护期间，被动/后台刷新（refetchConversationCanonical）附带 mark_read=false，避免把刚标的未读立刻洗掉；
 *  - 一旦切离该对话、重新点击该对话、发起新消息/收到 running=true、或收到 unread=false，立即释放保护，
 *    下次重新进入该对话时恢复默认 mark_read=true 自动清未读。
 */

export function buildConversationGetUrlWithOptions(apiBase, conversationIdStr, initialLimit, { markRead = true } = {}) {
  const id = encodeURIComponent(String(conversationIdStr || '').trim());
  const suffix = markRead === false ? '&mark_read=false' : '';
  return `${apiBase}/conversations/${id}?messages_limit=${initialLimit}${suffix}`;
}

export function shouldUseMarkReadFalseForRefetch(conversationId, holdSet, options) {
  if (options && options.markRead === false) return true;
  if (options && options.markRead === true) return false;
  const id = String(conversationId || '').trim();
  return Boolean(id && holdSet && holdSet.has(id));
}

export function applyInboxUnreadToWebHold(holdSet, { conversationId, unread, reason }, activeConversationId) {
  const id = String(conversationId || '').trim();
  if (!id) return holdSet;
  const next = new Set(holdSet);
  if (!unread) {
    next.delete(id);
    return next;
  }
  const activeId = String(activeConversationId || '').trim();
  if (reason === 'manual' && activeId && id === activeId) {
    next.add(id);
  }
  return next;
}

export function applyInboxSnapshotToWebHold(
  holdSet,
  unreadSnapshot,
  manualUnreadSnapshot,
  activeConversationId,
) {
  const snap = unreadSnapshot && typeof unreadSnapshot === 'object' ? unreadSnapshot : {};
  const manualSnap =
    manualUnreadSnapshot && typeof manualUnreadSnapshot === 'object' ? manualUnreadSnapshot : null;
  const next = new Set();
  if (holdSet && typeof holdSet[Symbol.iterator] === 'function') {
    for (const id of holdSet) {
      if (snap[id] === true) next.add(id);
    }
  }
  const activeId = String(activeConversationId || '').trim();
  if (activeId && snap[activeId] === true && manualSnap?.[activeId] === true) {
    next.add(activeId);
  }
  return next;
}

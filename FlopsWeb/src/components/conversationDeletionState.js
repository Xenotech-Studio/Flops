export function isConversationDeleting(conv) {
  if (!conv || typeof conv !== 'object') return false;
  return Boolean(conv.deleting) || conv.deletion_state === 'deleting';
}

export function parseDeleteConversationError(status, errJson) {
  const detail = errJson && typeof errJson === 'object' ? errJson.detail : null;
  const code =
    detail && typeof detail === 'object' && typeof detail.code === 'string'
      ? detail.code
      : '';
  const deletionState =
    detail && typeof detail === 'object' && typeof detail.deletion_state === 'string'
      ? detail.deletion_state
      : '';
  const pendingRecovery =
    code === 'conversation_delete_pending_recovery' ||
    code === 'conversation_delete_in_progress' ||
    deletionState === 'deleting';
  let message = `删除对话失败（HTTP ${status}）`;
  if (typeof detail === 'string' && detail.trim()) {
    message = detail.trim();
  } else if (detail && typeof detail === 'object' && typeof detail.message === 'string' && detail.message.trim()) {
    message = detail.message.trim();
  }
  return {
    code,
    pendingRecovery,
    retryable: Boolean(detail && typeof detail === 'object' && detail.retryable) || pendingRecovery,
    message,
  };
}

export function markConversationDeletingInList(list, conversationId, errorMessage = '') {
  if (!Array.isArray(list)) return list;
  const target = String(conversationId);
  return list.map((c) => {
    if (!c || String(c.id) !== target) return c;
    return {
      ...c,
      deleting: true,
      deletion_state: 'deleting',
      deletion_retryable: true,
      deletion_error: errorMessage || c.deletion_error || null,
    };
  });
}

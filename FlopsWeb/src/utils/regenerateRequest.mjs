/**
 * @typedef {{ convId: string, payload: {
 *   regenerate: boolean, regenerate_user_message_id?: string, regenerate_reply_message_id?: string, after_user_index?: number, regenerate_after_task_id?: string, regenerate_after_message_id?: string,
 *   message?: unknown, flops_refs?: unknown[], thinking_strength?: string, speed_preference?: string,
 * } }} RegenerateRequest
 */
/** Capture the wire payload once; confirmation must survive window reloads.
 * @param {{ convId: string, afterUserIndex?: number, userCountBefore?: number,
 *   userMessageId?: string, replyMessageId?: string, reprocessMessageId?: string, reprocessTaskId?: string, editedPayload?: string | {message?: unknown, flops_refs?: unknown[]},
 *   thinkingStrength?: string, speedPreference?: string }} input
 * @returns {RegenerateRequest}
 */
export function createRegenerateRequest({
  convId, afterUserIndex, userCountBefore = 0, reprocessTaskId = '', reprocessMessageId = '',
  editedPayload, thinkingStrength, speedPreference, replyMessageId = '', userMessageId = '',
}) {
  const userId = userMessageId.trim();
  const replyId = replyMessageId.trim();
  const taskId = reprocessTaskId.trim();
  const messageId = reprocessMessageId.trim();
  const eventAnchorCount = Number(Boolean(userId)) + Number(Boolean(replyId)) + Number(Boolean(messageId)) + Number(Boolean(taskId));
  if (eventAnchorCount > 1 || (eventAnchorCount && afterUserIndex != null)) {
    throw new Error('用户消息 ID、回复消息 ID、后台提醒消息 ID、task_id、user 序号只能选择一种重新回答锚点');
  }
  if (!convId || (!userId && !replyId && !messageId && !taskId && (afterUserIndex === undefined || !Number.isInteger(afterUserIndex) || afterUserIndex < 0))) {
    throw new Error('重新回答缺少有效目标');
  }
  if (replyId && editedPayload !== undefined) throw new Error('回复消息锚点不能携带用户编辑正文');
  const edit = typeof editedPayload === 'string' ? { message: editedPayload } : editedPayload;
  return {
    convId,
    payload: structuredClone({
      regenerate: true,
      ...(userId ? { regenerate_user_message_id: userId }
        : replyId ? { regenerate_reply_message_id: replyId }
        : messageId ? { regenerate_after_message_id: messageId }
        : taskId ? { regenerate_after_task_id: taskId }
        : { after_user_index: (afterUserIndex ?? 0) + userCountBefore }),
      ...(edit?.message !== undefined ? { message: edit.message } : {}),
      ...(Array.isArray(edit?.flops_refs) ? { flops_refs: edit.flops_refs } : {}),
      ...(thinkingStrength ? { thinking_strength: thinkingStrength } : {}),
      ...(speedPreference && speedPreference !== 'standard' ? { speed_preference: speedPreference } : {}),
    }),
  };
}

/** Return a fresh body so transport encryption fields never mutate the saved request.
 * @param {RegenerateRequest} request
 * @param {boolean} confirm
 */
export function regenerateRequestBody(request, confirm = false) {
  return {
    ...structuredClone(request.payload),
    ...(confirm ? { confirm_non_latest_regenerate: true } : {}),
  };
}

/** Resolve only the optimistic UI boundary; confirmation never calls this.
 * @param {{role: string, _msg_id?: string | null, task_event?: {task_id?: string} | null,
 *   isMeta?: boolean, arrival?: string, metadata?: {background_event_anchor?: string},
 *   blocks?: {type?: string, _msg_id?: string | null}[]}[]} messages
 * @param {RegenerateRequest} request
 * @param {number} userCountBefore
 */
export function findRegenerateTarget(messages, request, userCountBefore = 0) {
  const { regenerate_user_message_id: userId, regenerate_reply_message_id: replyId, regenerate_after_message_id: messageId, regenerate_after_task_id: taskId,
    after_user_index: userIndex } = request.payload;
  if (userId) return messages.findIndex(m => m.role === 'user' && !m.isMeta && m.arrival !== 'injection' && m._msg_id === userId);
  if (replyId) {
    const reply = messages.findIndex(m => m.role === 'assistant' && m._msg_id === replyId);
    const eventAnchor = messages[reply]?.metadata?.background_event_anchor;
    if (eventAnchor) {
      return messages.findIndex((m, i) => i < reply && (
        (m.role === 'task_event' && m._msg_id === eventAnchor) ||
        (m.role === 'assistant' && m.blocks?.some(block => block.type === 'task_event' && block._msg_id === eventAnchor))
      ));
    }
    for (let i = reply - 1; i >= 0; i -= 1) {
      const m = messages[i];
      if (m.arrival !== 'injection' && ((m.role === 'user' && !m.isMeta) || m.role === 'task_event')) return i;
    }
    // The input can be outside the current window. Only the server resolves
    // the canonical boundary; -1 means an empty local projection, not failure.
    return -1;
  }
  if (messageId) {
    return messages.findIndex(m => m.role === 'task_event' && m._msg_id === messageId);
  }
  if (taskId) {
    const matches = messages.map((m, i) => m.role === 'task_event' && m.task_event?.task_id === taskId ? i : -1)
      .filter(i => i >= 0);
    if (matches.length > 1) throw new Error('同一任务有多条后台提醒，请刷新后点击具体提醒，使用消息 ID 重试');
    return matches[0] ?? -1;
  }
  let index = userCountBefore;
  return messages.findIndex(m => m.role === 'user' && !m.isMeta && m.arrival !== 'injection' && index++ === userIndex);
}

/** One identity resolver for reply, error, empty reply and edit controls.
 * Never cross an unacknowledged independent input to replay an older turn.
 * @param {{role: string, _msg_id?: string | null, isMeta?: boolean, arrival?: string}[]} messages
 * @param {number} index
 * @returns {{replyMessageId?: string, userMessageId?: string, reprocessMessageId?: string} | null}
 */
export function resolveRegenerateAnchor(messages, index) {
  for (let i = Math.min(index, messages.length - 1); i >= 0; i -= 1) {
    const m = messages[i];
    if (m.role === 'assistant') {
      if (m._msg_id) return { replyMessageId: m._msg_id };
      if (Array.isArray(m.blocks) && m.blocks.some(b => b?.type === 'task_event' && b.arrival !== 'injection')) {
        return null;
      }
      continue;
    }
    if (m.arrival === 'injection') continue;
    if (m.role === 'user' && !m.isMeta) return m._msg_id ? { userMessageId: m._msg_id } : null;
    if (m.role === 'task_event') return m._msg_id ? { reprocessMessageId: m._msg_id } : null;
  }
  return null;
}

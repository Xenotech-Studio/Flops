/**
 * @typedef {{ convId: string, payload: {
 *   regenerate: boolean, after_user_index?: number, regenerate_after_task_id?: string, regenerate_after_message_id?: string,
 *   message?: unknown, flops_refs?: unknown[], thinking_strength?: string,
 * } }} RegenerateRequest
 */
/** Capture the wire payload once; confirmation must survive window reloads.
 * @param {{ convId: string, afterUserIndex?: number, userCountBefore?: number,
 *   reprocessMessageId?: string, reprocessTaskId?: string, editedPayload?: string | {message?: unknown, flops_refs?: unknown[]},
 *   thinkingStrength?: string }} input
 * @returns {RegenerateRequest}
 */
export function createRegenerateRequest({
  convId, afterUserIndex, userCountBefore = 0, reprocessTaskId = '', reprocessMessageId = '',
  editedPayload, thinkingStrength,
}) {
  const taskId = reprocessTaskId.trim();
  const messageId = reprocessMessageId.trim();
  const eventAnchorCount = Number(Boolean(messageId)) + Number(Boolean(taskId));
  if (eventAnchorCount > 1 || (eventAnchorCount && afterUserIndex != null)) {
    throw new Error('消息 ID、task_id、user 序号只能选择一种重新回答锚点');
  }
  if (!convId || (!messageId && !taskId && (afterUserIndex === undefined || !Number.isInteger(afterUserIndex) || afterUserIndex < 0))) {
    throw new Error('重新回答缺少有效目标');
  }
  const edit = typeof editedPayload === 'string' ? { message: editedPayload } : editedPayload;
  return {
    convId,
    payload: structuredClone({
      regenerate: true,
      ...(messageId ? { regenerate_after_message_id: messageId }
        : taskId ? { regenerate_after_task_id: taskId }
        : { after_user_index: (afterUserIndex ?? 0) + userCountBefore }),
      ...(edit?.message !== undefined ? { message: edit.message } : {}),
      ...(Array.isArray(edit?.flops_refs) ? { flops_refs: edit.flops_refs } : {}),
      ...(thinkingStrength ? { thinking_strength: thinkingStrength } : {}),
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
 *   isMeta?: boolean, arrival?: string}[]} messages
 * @param {RegenerateRequest} request
 * @param {number} userCountBefore
 */
export function findRegenerateTarget(messages, request, userCountBefore = 0) {
  const { regenerate_after_message_id: messageId, regenerate_after_task_id: taskId,
    after_user_index: userIndex } = request.payload;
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

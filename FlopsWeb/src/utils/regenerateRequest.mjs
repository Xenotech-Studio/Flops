/**
 * @typedef {{ convId: string, payload: {
 *   regenerate: boolean, after_user_index?: number, regenerate_after_task_id?: string,
 *   message?: unknown, flops_refs?: unknown[], thinking_strength?: string,
 * } }} RegenerateRequest
 */
/** Capture the wire payload once; confirmation must survive window reloads.
 * @param {{ convId: string, afterUserIndex?: number, userCountBefore?: number,
 *   reprocessTaskId?: string, editedPayload?: string | {message?: unknown, flops_refs?: unknown[]},
 *   thinkingStrength?: string }} input
 * @returns {RegenerateRequest}
 */
export function createRegenerateRequest({
  convId, afterUserIndex, userCountBefore = 0, reprocessTaskId = '',
  editedPayload, thinkingStrength,
}) {
  const taskId = reprocessTaskId.trim();
  if (!convId || (!taskId && (afterUserIndex === undefined || !Number.isInteger(afterUserIndex) || afterUserIndex < 0))) {
    throw new Error('重新回答缺少有效目标');
  }
  const edit = typeof editedPayload === 'string' ? { message: editedPayload } : editedPayload;
  return {
    convId,
    payload: structuredClone({
      regenerate: true,
      ...(taskId ? { regenerate_after_task_id: taskId }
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

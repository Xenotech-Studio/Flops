/** A delivery receipt is not a cancellable queue item. Never infer state from text. */
export function isPendingInput(item) {
  return !item.message_id && !item.delivered_at &&
    !['delivered', 'completed', 'failed', 'cancelled'].includes(item.state);
}

export function cancellationOutcome(result, id) {
  if (result?.protocol !== 2 || (result.receipt && result.receipt.client_msg_id !== id)) {
    throw new Error('服务端未返回匹配的取消回执，消息已保留，请刷新或升级后重试');
  }
  const receipt = result.receipt;
  if (result.cancelled || !receipt || receipt.state === 'cancelled') {
    return { remove: true, message: '' };
  }
  if (!isPendingInput(receipt)) {
    return { remove: true, message: receipt.state === 'failed'
      ? '本次处理已结束，已移除过期的待发显示；消息记录仍保留。'
      : '这条消息已进入对话，已移除过期的待发显示；此操作不会撤回消息或停止回复。' };
  }
  return { remove: false, message: '服务端正在接收这条消息，暂时无法取消，已刷新状态；如需停止回复，请使用停止按钮。' };
}

export async function cancelAndRefreshInput({ cancel, refresh, remove, notify, id }) {
  let outcome;
  try {
    outcome = cancellationOutcome(await cancel(), id);
    if (outcome.remove) remove();
  } finally {
    await refresh();
  }
  if (outcome.message) notify(outcome.message);
  return outcome;
}

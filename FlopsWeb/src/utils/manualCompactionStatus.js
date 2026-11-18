export const MANUAL_COMPACTION_RUNNING_MESSAGE = '正在压缩当前对话上下文…';

/** Map the additive server status payload onto the existing hover-card states. */
export function manualCompactionStatusForUi(payload) {
  if (!payload || typeof payload !== 'object') {
    return { state: 'error', message: '暂时无法确认压缩状态，请稍后刷新。' };
  }
  const status = String(payload.status || '').trim();
  const code = String(payload.code || '').trim();
  if (status === 'idle') return null;
  if (status === 'running' || code === 'compaction_in_progress') {
    return {
      state: 'running',
      message: String(payload.message || MANUAL_COMPACTION_RUNNING_MESSAGE),
    };
  }
  if (payload.compacted === true || status === 'compacted') {
    const genNote = Number.isInteger(payload.generation) ? `（第 ${payload.generation} 代）` : '';
    return { state: 'compacted', message: `已完成上下文压缩${genNote}` };
  }
  if (status === 'noop') {
    return {
      state: 'noop',
      message: String(payload.message || payload.detail || '当前对话暂无可压缩的历史内容'),
    };
  }
  if (status === 'unknown') {
    return {
      state: 'error',
      message: String(payload.message || '暂时无法确认压缩状态，请稍后刷新。'),
    };
  }
  return {
    state: 'error',
    message: String(payload.message || payload.detail || '上下文压缩失败，已保留原状态'),
  };
}

export const MANUAL_COMPACTION_RUNNING_MESSAGE = '正在压缩当前对话上下文…';
export const MANUAL_COMPACTION_UNKNOWN_MESSAGE = '暂时无法确认本次压缩结果，请稍后刷新。';

function isRecognizedPayload(payload) {
  if (!payload || typeof payload !== 'object') return false;
  const status = String(payload.status || '').trim();
  const code = String(payload.code || '').trim();
  return (
    payload.compacted === true ||
    ['idle', 'running', 'compacted', 'noop', 'failed', 'conflict', 'unknown'].includes(status) ||
    code === 'compaction_in_progress'
  );
}

function unknownResult(message = MANUAL_COMPACTION_UNKNOWN_MESSAGE) {
  return {
    ok: false,
    compacted: false,
    status: 'unknown',
    code: 'compaction_result_unknown',
    message,
  };
}

async function recoverFromStatus(readStatus) {
  try {
    const payload = await readStatus();
    if (!isRecognizedPayload(payload) || String(payload.status || '').trim() === 'idle') {
      return { source: 'status', payload: unknownResult() };
    }
    return { source: 'status', payload };
  } catch {
    return { source: 'status_error', payload: unknownResult() };
  }
}

/**
 * A failed/aborted POST does not establish whether the server committed the compaction.
 * Reconcile ambiguous results through the authenticated status endpoint before rendering.
 */
export async function resolveManualCompactionPost({ submit, readStatus }) {
  let result;
  try {
    result = await submit();
  } catch {
    return recoverFromStatus(readStatus);
  }

  const payload = result?.payload;
  const httpStatus = Number(result?.httpStatus);
  const ambiguousHttp = Number.isFinite(httpStatus) && httpStatus >= 500;
  const ambiguousPayload = !isRecognizedPayload(payload) || String(payload?.status || '').trim() === 'unknown';
  if (ambiguousHttp || ambiguousPayload) {
    return recoverFromStatus(readStatus);
  }
  return { source: 'post', payload };
}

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
    const generation = Number.isInteger(payload.generation)
      ? payload.generation
      : payload.current_generation;
    const genNote = Number.isInteger(generation) ? `（第 ${generation} 代）` : '';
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
      message: String(payload.message || MANUAL_COMPACTION_UNKNOWN_MESSAGE),
    };
  }
  if (status === 'failed') {
    return {
      state: 'error',
      message: String(payload.message || payload.detail || '上下文压缩未完成，服务端未提供具体原因。'),
    };
  }
  if (status === 'conflict') {
    return {
      state: 'error',
      message: String(payload.message || payload.detail || '当前无法开始上下文压缩，请稍后重试。'),
    };
  }
  return {
    state: 'error',
    message: MANUAL_COMPACTION_UNKNOWN_MESSAGE,
  };
}

/**
 * Account-scoped conversation archive sync engine (FlopsWeb).
 *
 * Server-authoritative Option A model (zero localStorage WAL / zero cross-tab locks):
 * - SQLite on the server is the single source of truth; `PUT /api/user/conversation-archives/{id}`
 *   commits membership and returns the post-commit snapshot in ONE atomic transaction.
 * - Non-optimistic writes: neither archive nor unarchive changes `archiveIds` (nor navigates)
 *   before the server authoritatively confirms. Unarchive NEVER briefly exposes a hidden item.
 * - Optional idempotent `op_id` + read-only status query (`GET ?op_id=...`):
 *   - On timeout / network disconnect / 5xx, the original `PUT` may still be executing on the
 *     server. The engine marks the item in-memory as `resultUnknown` (exposed in `unconfirmedIds`),
 *     NEVER auto-retries `PUT`, and lets the user query read-only status (`checkUnknownOp`),
 *     explicitly retry with the SAME idempotent `op_id` (`retryUnknownOp` — cannot overwrite
 *     a later concurrent write from another device), or dismiss (`dismissUnknownOp`).
 *   - When SSE later delivers a newer snapshot (e.g. delayed `PUT` committed), a read-only
 *     `GET ?op_id=...` automatically checks and clears resolved unknown entries.
 * - Connection-bound SSE (`connectionId`): only advances monotonically on the same epoch; epoch
 *   changes or first-frame rollbacks confirm via a fresh authoritative `GET` without rolling back
 *   newer frames that arrived concurrently.
 */

const UNSUPPORTED_STATUSES = new Set([404, 405, 501]);
const MAX_RECONFIRM_ATTEMPTS = 3;

let nextOpSeq = 0;

function makeOpId() {
  nextOpSeq += 1;
  if (typeof globalThis !== 'undefined' && globalThis.crypto && typeof globalThis.crypto.randomUUID === 'function') {
    return globalThis.crypto.randomUUID();
  }
  const rand = Math.random().toString(36).slice(2, 10);
  return `op_${Date.now()}_${nextOpSeq}_${rand}`;
}

export function isArchiveUnsupportedStatus(status) {
  return UNSUPPORTED_STATUSES.has(Number(status));
}

export function validArchiveFrame(frame) {
  if (!frame || typeof frame !== 'object') return false;
  if (!Array.isArray(frame.conversation_ids)) return false;
  if (!Number.isInteger(frame.seq) || frame.seq < 0) return false;
  if (frame.epoch !== undefined && (typeof frame.epoch !== 'string' || frame.epoch.trim().length === 0)) {
    return false;
  }
  return frame.conversation_ids.every((id) => typeof id === 'string' && id.trim().length > 0);
}

export function normalizeArchiveFrame(frame) {
  const seen = new Set();
  const ids = [];
  for (let i = 0; i < frame.conversation_ids.length; i += 1) {
    const id = frame.conversation_ids[i].trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    ids.push(id);
  }
  return {
    conversation_ids: ids,
    seq: frame.seq,
    epoch: frame.epoch,
  };
}

export function createArchiveHttpError(status, message) {
  const err = new Error(message || `归档同步失败 (${status})`);
  err.status = status;
  return err;
}

function createAuthoritativeConflictError(archived) {
  const err = new Error(
    archived
      ? '服务端最新状态显示该对话当前未归档，已按服务端状态更新'
      : '服务端最新状态显示该对话当前仍为已归档，已按服务端状态更新',
  );
  err.confirmationConflict = true;
  err.authoritativeConflict = true;
  return err;
}

function createUnknownOutcomeError(cause, opId) {
  const isTimeout = cause?.name === 'TimeoutError';
  const err = new Error(
    isTimeout
      ? '归档操作超时，结果暂不确定（服务端可能仍在处理）。请点击「查询状态」核实，系统不会自动重试以免覆盖并发操作。'
      : '网络中断或服务端异常，操作结果暂不确定。请点击「查询状态」核实，系统不会自动重试以免覆盖并发操作。',
  );
  err.resultUnknown = true;
  err.confirmationPending = true;
  err.opId = opId;
  if (cause?.status) err.status = cause.status;
  if (cause) err.cause = cause;
  return err;
}

function isDefinitiveClientRejection(error) {
  const status = Number(error?.status);
  return status === 400 || status === 401 || status === 403 || status === 404 || status === 422;
}

export function createConversationArchiveSync({
  request,
  onChange,
  onError,
}) {
  let serverFrame = null;
  let supported = false;
  let unsupported = false;
  let pending = [];
  // Purely in-memory ambiguous timeout/disconnect entries: Map<convId, { id, archived, opId, baseEpoch, baseSeq }>
  const unknownOps = new Map();
  let sending = false;
  let disposed = false;
  let rollbackGen = 0;
  let frameRevision = 0;
  let lastAcceptedMeta = { source: null, connectionId: null };
  let latestRead = 0;
  let latestRefreshRun = null;
  let rollbackConfirmMinReadId = 0;
  const seenConnectionIds = new Set();
  const abortController = typeof AbortController !== 'undefined' ? new AbortController() : null;

  const emit = () => {
    if (disposed) return;
    const baseIds = supported && serverFrame ? [...serverFrame.conversation_ids] : [];
    const busyIds = new Set(pending.map((p) => p.id));
    const unconfirmedIds = new Set(unknownOps.keys());
    const pendingIds = new Set([...busyIds, ...unconfirmedIds]);
    const unknownDetails = {};
    for (const [id, entry] of unknownOps.entries()) {
      unknownDetails[id] = {
        id: entry.id,
        archived: entry.archived,
        opId: entry.opId,
      };
    }
    onChange?.({
      archiveIds: baseIds,
      archivedIds: new Set(baseIds),
      serverArchiveIds: [...baseIds],
      supported,
      unsupported,
      seq: serverFrame ? serverFrame.seq : -1,
      epoch: serverFrame?.epoch,
      busyIds,
      pendingIds,
      unconfirmedIds,
      unknownDetails,
    });
  };

  const scheduleReadOnlyUnknownChecks = () => {
    if (disposed || unknownOps.size === 0) return;
    const entries = [...unknownOps.values()];
    for (let i = 0; i < entries.length; i += 1) {
      const entry = entries[i];
      if (pending.some((p) => p.id === entry.id)) continue;
      void checkUnknownOp(entry.id, { silentOnNotFound: true }).catch(() => {});
    }
  };

  const accept = (
    rawFrame,
    { allowEpochChange = false, allowRollback = false, source = 'unknown', connectionId = null } = {},
  ) => {
    if (disposed || !validArchiveFrame(rawFrame)) return false;
    const frame = normalizeArchiveFrame(rawFrame);
    const previous = serverFrame;
    if (previous) {
      const sameEpoch = previous.epoch === frame.epoch;
      if (sameEpoch) {
        if (frame.seq === previous.seq) return false;
        if (frame.seq < previous.seq && !allowRollback) return false;
      } else if (!allowEpochChange) {
        return false;
      }
    }
    const isRollbackOrEpochSwitch = Boolean(
      previous && (previous.epoch !== frame.epoch || frame.seq < previous.seq),
    );
    if (isRollbackOrEpochSwitch) {
      rollbackGen += 1;
    }
    serverFrame = frame;
    frameRevision += 1;
    lastAcceptedMeta = { source, connectionId };
    supported = true;
    unsupported = false;
    emit();
    if (source === 'sse' && unknownOps.size > 0) {
      scheduleReadOnlyUnknownChecks();
    }
    return true;
  };

  const shouldReconfirmAfterDiscard = (confirmTrigger) => {
    if (!confirmTrigger || !serverFrame) return false;
    if (confirmTrigger.epoch !== serverFrame.epoch) return true;
    if (confirmTrigger.seq < serverFrame.seq) {
      const sameSseConnProgressed =
        lastAcceptedMeta.source === 'sse' &&
        confirmTrigger.connectionId !== undefined &&
        confirmTrigger.connectionId !== null &&
        lastAcceptedMeta.connectionId === confirmTrigger.connectionId;
      return !sameSseConnProgressed;
    }
    return false;
  };

  const refreshInternal = ({
    silentOnError = false,
    confirmRollback = false,
    confirmTrigger = null,
    confirmAttempt = 0,
    opId = null,
  } = {}) => {
    if (disposed) return Promise.resolve({ status: 'aborted', frame: null, opStatus: null, error: null });
    const readId = ++latestRead;
    if (confirmRollback) {
      rollbackConfirmMinReadId = readId;
    }
    const startRollbackGen = rollbackGen;
    const startFrameRevision = frameRevision;

    const run = (async () => {
      try {
        const raw = await request(undefined, {
          signal: abortController?.signal,
          ...(opId ? { opId } : {}),
        });
        if (disposed) return { status: 'aborted', frame: null, opStatus: null, error: null };
        if (!validArchiveFrame(raw)) {
          const err = new Error('归档接口返回了无效数据，请重试。');
          if (!silentOnError) onError?.(err);
          return { status: 'failed', frame: null, opStatus: null, error: err };
        }
        const opStatus = raw?.op_status && typeof raw.op_status === 'object' ? raw.op_status : null;
        const normalizedRaw = normalizeArchiveFrame(raw);
        const isLatestRead = readId === latestRead;
        const canConfirmRollback =
          rollbackConfirmMinReadId > 0 &&
          readId >= rollbackConfirmMinReadId &&
          isLatestRead;
        const frameAdvancedDuringRead = frameRevision !== startFrameRevision;

        if (!isLatestRead) {
          if (opId && opStatus) {
            // Even if a newer GET supersedes the snapshot, op_status for our specific opId is still factual.
            return { status: 'superseded', frame: serverFrame, opStatus, error: null };
          }
          if (latestRefreshRun && latestRefreshRun !== run) {
            return await latestRefreshRun;
          }
          return { status: 'superseded', frame: serverFrame, opStatus, error: null };
        }

        if (frameAdvancedDuringRead) {
          if (canConfirmRollback) {
            rollbackConfirmMinReadId = 0;
          }
          if (
            confirmRollback &&
            confirmAttempt < MAX_RECONFIRM_ATTEMPTS &&
            shouldReconfirmAfterDiscard(confirmTrigger)
          ) {
            return await refreshInternal({
              silentOnError,
              confirmRollback: true,
              confirmTrigger,
              confirmAttempt: confirmAttempt + 1,
              opId,
            });
          }
          if (
            !confirmRollback &&
            startRollbackGen === rollbackGen &&
            serverFrame &&
            normalizedRaw.epoch === serverFrame.epoch &&
            normalizedRaw.seq > serverFrame.seq
          ) {
            accept(normalizedRaw, { allowEpochChange: false, allowRollback: false, source: 'get' });
            return { status: 'applied', frame: serverFrame, opStatus, error: null };
          }
          return { status: 'discarded', frame: serverFrame, opStatus, error: null };
        }

        if (canConfirmRollback) {
          rollbackConfirmMinReadId = 0;
        }
        const changedEpoch = Boolean(serverFrame && serverFrame.epoch !== normalizedRaw.epoch);
        if (startRollbackGen !== rollbackGen && !canConfirmRollback) {
          return { status: 'discarded', frame: serverFrame, opStatus, error: null };
        }
        const allowRollback = canConfirmRollback || (changedEpoch && isLatestRead);
        const allowEpochChange = !serverFrame || isLatestRead;
        const applied = accept(normalizedRaw, {
          allowEpochChange,
          allowRollback,
          source: 'get',
        });
        return {
          status:
            applied ||
            (serverFrame && serverFrame.epoch === normalizedRaw.epoch && serverFrame.seq === normalizedRaw.seq)
              ? 'applied'
              : 'discarded',
          frame: serverFrame || normalizedRaw,
          opStatus,
          error: null,
        };
      } catch (error) {
        if (disposed) return { status: 'aborted', frame: null, opStatus: null, error };
        if (isArchiveUnsupportedStatus(error?.status)) {
          if (!supported) {
            unsupported = true;
            emit();
          }
          return { status: 'unsupported', frame: null, opStatus: null, error };
        }
        if (!silentOnError && error?.name !== 'AbortError') {
          onError?.(error);
        }
        return { status: 'failed', frame: null, opStatus: null, error };
      }
    })();

    latestRefreshRun = run;
    return run;
  };

  const refresh = async (opts = {}) => {
    const res = await refreshInternal(opts);
    if (res.status === 'failed') {
      throw res.error;
    }
    if (res.status === 'unsupported' || res.status === 'aborted') {
      return null;
    }
    // After a user/reconnect refresh, also run read-only status queries for any unknown ops.
    if (!opts.opId && unknownOps.size > 0) {
      scheduleReadOnlyUnknownChecks();
    }
    return serverFrame;
  };

  const checkUnknownOp = async (id, { silentOnNotFound = false } = {}) => {
    const sid = String(id ?? '').trim();
    const entry = unknownOps.get(sid);
    if (!entry) {
      await refresh({ silentOnError: silentOnNotFound });
      return { status: 'none', frame: serverFrame };
    }
    const res = await refreshInternal({ silentOnError: silentOnNotFound, opId: entry.opId });
    if (disposed || res.status === 'aborted') {
      return { status: 'aborted', frame: null };
    }
    if (res.status === 'failed') {
      throw res.error;
    }
    // Re-check entry still matches (in case user retried/dismissed while GET was in flight)
    const liveEntry = unknownOps.get(sid);
    if (!liveEntry || liveEntry.opId !== entry.opId) {
      return { status: 'settled', frame: serverFrame };
    }

    const opStatus = res.opStatus;
    if (opStatus && opStatus.op_id === entry.opId) {
      if (opStatus.status === 'applied') {
        unknownOps.delete(sid);
        emit();
        if (serverFrame && serverFrame.conversation_ids.includes(sid) !== entry.archived) {
          onError?.(createAuthoritativeConflictError(entry.archived));
        }
        return { status: 'applied', frame: serverFrame, opStatus };
      }
      if (opStatus.status === 'not_found') {
        // Original PUT may still be executing on the server — stay honestly unknown!
        if (!silentOnNotFound) {
          const infoErr = new Error(
            '服务端尚未记录该操作（原请求可能仍在处理中或未送达），可稍后再次查询状态或手动重试。',
          );
          infoErr.resultUnknown = true;
          infoErr.opNotFound = true;
          onError?.(infoErr);
        }
        return { status: 'not_found', frame: serverFrame, opStatus };
      }
    }

    // Old server without op_status support: resolve only if authoritative snapshot progressed
    // to match the desired outcome; otherwise stay unknown until user retries or dismisses.
    if (serverFrame) {
      const progressed =
        serverFrame.epoch !== entry.baseEpoch || serverFrame.seq > entry.baseSeq;
      if (progressed && serverFrame.conversation_ids.includes(sid) === entry.archived) {
        unknownOps.delete(sid);
        emit();
        return { status: 'inferred_applied', frame: serverFrame };
      }
    }
    if (!silentOnNotFound) {
      const infoErr = new Error('当前服务端未返回操作回执，状态暂未变化；可稍后重试或忽略提示。');
      infoErr.resultUnknown = true;
      onError?.(infoErr);
    }
    return { status: 'unknown', frame: serverFrame };
  };

  const receive = (rawFrame, options = {}) => {
    if (disposed || !validArchiveFrame(rawFrame)) return;
    const hasConnId = options && options.connectionId !== undefined && options.connectionId !== null;
    const connId = hasConnId ? options.connectionId : null;
    let isFirstValidOnConn = false;
    if (hasConnId) {
      if (!seenConnectionIds.has(connId)) {
        isFirstValidOnConn = true;
        if (seenConnectionIds.size >= 64) {
          const oldest = seenConnectionIds.values().next().value;
          seenConnectionIds.delete(oldest);
        }
        seenConnectionIds.add(connId);
      }
    }

    if (!serverFrame) {
      accept(rawFrame, { allowEpochChange: true, allowRollback: false, source: 'sse', connectionId: connId });
      return;
    }
    if (rawFrame.epoch !== serverFrame.epoch) {
      void refreshInternal({
        silentOnError: true,
        confirmRollback: true,
        confirmTrigger: { epoch: rawFrame.epoch, seq: rawFrame.seq, connectionId: connId },
      });
      return;
    }
    if (rawFrame.seq > serverFrame.seq) {
      accept(rawFrame, { allowEpochChange: false, allowRollback: false, source: 'sse', connectionId: connId });
      return;
    }
    if (rawFrame.seq < serverFrame.seq && isFirstValidOnConn) {
      void refreshInternal({
        silentOnError: true,
        confirmRollback: true,
        confirmTrigger: { epoch: rawFrame.epoch, seq: rawFrame.seq, connectionId: connId },
      });
    }
  };

  const drain = async () => {
    if (sending || disposed) return;
    sending = true;
    try {
      while (pending.length > 0 && !disposed) {
        const current = pending[0];
        current.baseEpoch = serverFrame?.epoch;
        current.baseSeq = serverFrame ? serverFrame.seq : -1;
        const startReadId = latestRead;
        try {
          const raw = await request(
            { id: current.id, archived: current.archived, op_id: current.opId },
            { signal: abortController?.signal },
          );
          if (disposed) break;
          if (!validArchiveFrame(raw)) {
            throw new Error('归档接口返回了无效数据，请重试。');
          }
          const putFrame = normalizeArchiveFrame(raw);

          // Single-transaction SQLite PUT 200 OK is authoritative!
          if (!serverFrame) {
            accept(putFrame, { allowEpochChange: true, allowRollback: false, source: 'put' });
          } else if (putFrame.epoch === serverFrame.epoch) {
            // Same epoch: adopt only if strictly newer; if SSE already delivered a higher seq, keep SSE.
            accept(putFrame, { allowEpochChange: false, allowRollback: false, source: 'put' });
          } else if (latestRead === startReadId) {
            // Epoch changed (e.g. "0" -> uuid on first archive) and no newer GET started during PUT.
            accept(putFrame, { allowEpochChange: true, allowRollback: true, source: 'put' });
          } else if (latestRefreshRun) {
            // A newer GET started while PUT was in flight; wait for it to settle authoritative epoch.
            await latestRefreshRun;
            if (disposed) break;
            if (serverFrame && putFrame.epoch === serverFrame.epoch) {
              accept(putFrame, { allowEpochChange: false, allowRollback: false, source: 'put' });
            }
          }

          if (pending[0] === current) pending.shift();
          // This op settled authoritatively on the server — clear any prior unknown state for this ID.
          unknownOps.delete(current.id);
          emit();

          if (serverFrame && serverFrame.conversation_ids.includes(current.id) === current.archived) {
            current.resolve(serverFrame);
          } else {
            const conflictErr = createAuthoritativeConflictError(current.archived);
            onError?.(conflictErr);
            current.reject(conflictErr);
          }
        } catch (error) {
          if (disposed) break;
          if (pending[0] === current) pending.shift();

          if (isDefinitiveClientRejection(error)) {
            // Server definitively rejected before mutating state — do NOT mark unknown, do NOT alter existing unknownOps.
            emit();
            onError?.(error);
            current.reject(error);
          } else if (error?.name === 'AbortError' && abortController?.signal?.aborted) {
            const dispErr = new Error('归档会话已切换');
            dispErr.disposed = true;
            current.reject(dispErr);
          } else {
            // Ambiguous timeout / disconnect / 5xx: server may still be executing PUT!
            // Record in-memory as resultUnknown; NEVER auto-retry PUT!
            unknownOps.set(current.id, {
              id: current.id,
              archived: current.archived,
              opId: current.opId,
              baseEpoch: current.baseEpoch,
              baseSeq: current.baseSeq,
            });
            emit();
            const unknownErr = createUnknownOutcomeError(error, current.opId);
            onError?.(unknownErr);
            current.reject(unknownErr);
          }
        }
      }
    } finally {
      sending = false;
      if (pending.length > 0 && !disposed) {
        void drain();
      }
    }
  };

  const enqueueWrite = (id, archived, explicitOpId = null) => {
    const sid = String(id ?? '').trim();
    if (disposed) {
      const err = new Error('归档会话已切换');
      err.disposed = true;
      return Promise.reject(err);
    }
    if (!sid) {
      return Promise.reject(new Error('无效的对话 ID'));
    }
    if (!supported) {
      const err = new Error('当前服务端暂不支持跨设备归档');
      err.archiveUnsupported = true;
      return Promise.reject(err);
    }
    const desired = Boolean(archived);
    const existingUnknown = unknownOps.get(sid);
    // Reuse the same idempotent op_id when explicitly retrying the same direction on an unknown op,
    // so if the original PUT already ran & another device later flipped state, server replays without overwriting!
    const opId =
      explicitOpId ||
      (existingUnknown && existingUnknown.archived === desired ? existingUnknown.opId : makeOpId());

    return new Promise((resolve, reject) => {
      pending.push({
        id: sid,
        archived: desired,
        opId,
        baseEpoch: serverFrame?.epoch,
        baseSeq: serverFrame ? serverFrame.seq : -1,
        resolve,
        reject,
      });
      emit();
      void drain();
    });
  };

  return {
    start() {
      return refresh({ silentOnError: true }).catch(() => null);
    },
    refresh,
    receive,
    setArchived(id, archived) {
      return enqueueWrite(id, archived, null);
    },
    checkUnknownOp,
    retryUnknownOp(id) {
      const sid = String(id ?? '').trim();
      const entry = unknownOps.get(sid);
      if (!entry) {
        return refresh({ silentOnError: false });
      }
      return enqueueWrite(entry.id, entry.archived, entry.opId);
    },
    dismissUnknownOp(id) {
      const sid = String(id ?? '').trim();
      if (!sid || !unknownOps.has(sid)) return;
      unknownOps.delete(sid);
      emit();
    },
    clearConversation(id) {
      const sid = String(id ?? '').trim();
      if (!sid) return;
      if (unknownOps.delete(sid)) {
        emit();
      }
    },
    dispose() {
      disposed = true;
      rollbackGen += 1;
      try {
        abortController?.abort();
      } catch {
        /* ignore */
      }
      const dropped = pending;
      pending = [];
      unknownOps.clear();
      for (let i = 0; i < dropped.length; i += 1) {
        const err = new Error('归档会话已切换');
        err.disposed = true;
        dropped[i].reject(err);
      }
    },
  };
}

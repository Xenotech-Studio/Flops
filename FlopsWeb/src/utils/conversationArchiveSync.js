/**
 * Account-scoped conversation archive sync engine (FlopsWeb).
 *
 * Minimal verifiable server-authoritative model (zero localStorage WAL / zero unsafe retry):
 * - SQLite on the server is the single source of truth; `PUT /api/user/conversation-archives/{id}`
 *   commits membership, increments per-conversation `item_rev` (including same-state writes),
 *   and returns the post-commit snapshot in ONE `BEGIN IMMEDIATE` transaction.
 * - Non-optimistic writes: neither archive nor unarchive changes `archiveIds` (nor navigates)
 *   before authoritative server confirmation.
 * - Per-conversation precondition (`expected_item_rev`): when supported by the server, every
 *   `PUT` carries the conversation's known `item_rev`. Any delayed first `PUT` OR post-eviction
 *   duplicate packet arriving after another device (including old clients) wrote that conversation
 *   fails with HTTP `409 Conflict` and syncs the latest authoritative snapshot instead of
 *   overwriting newer intent.
 * - Honest unknown-outcome handling (timeout / disconnect / 5xx):
 *   - Marks the item in-memory as `resultUnknown` (`unconfirmedIds`) and **disables retry** while
 *     unknown (`not_found` does NOT prove non-execution; receipts are bounded by 24h / 200 ops).
 *   - Offers strictly read-only status query (`checkUnknownOp` -> `GET ?op_id=...&include_item_revs=1`,
 *     verifying `op_id + conversation_id + archived`) and explicit manual `dismissUnknownOp`.
 *   - Against old servers without receipt support, retry remains disabled and the user is told
 *     honestly to inspect the refreshed list and dismiss.
 * - Epoch-transition & `0/0` concurrent-GET reconciliation: when a concurrent `GET` races with an
 *   epoch-changing `PUT`, resolves cleanly into Success, Authoritative Conflict, or Unknown
 *   (never falsely rejecting a successful `0/0 -> new_epoch/1` first archive).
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

export function createArchiveHttpError(status, message, extra = null) {
  const err = new Error(message || `归档同步失败 (${status})`);
  err.status = status;
  if (extra && typeof extra === 'object') {
    Object.assign(err, extra);
  }
  return err;
}

function createAuthoritativeConflictError(archived, customMessage = '') {
  const err = new Error(
    customMessage ||
      (archived
        ? '服务端最新状态显示该对话当前未归档，已按服务端状态更新'
        : '服务端最新状态显示该对话当前仍为已归档，已按服务端状态更新'),
  );
  err.confirmationConflict = true;
  err.authoritativeConflict = true;
  return err;
}

function createUnknownOutcomeError(cause, opId, customMessage = '') {
  const isTimeout = cause?.name === 'TimeoutError';
  const err = new Error(
    customMessage ||
      (isTimeout
        ? '归档操作超时，结果暂不确定（服务端可能仍在处理）。已禁用直接重试，请点击「查询状态」核实。'
        : '网络中断或服务端异常，操作结果暂不确定。已禁用直接重试，请点击「查询状态」核实。'),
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

function verifyAppliedReceipt(opStatus, expected) {
  if (!opStatus || typeof opStatus !== 'object') return false;
  return (
    opStatus.status === 'applied' &&
    opStatus.op_id === expected.opId &&
    opStatus.conversation_id === expected.id &&
    opStatus.archived === expected.archived
  );
}

export function createConversationArchiveSync({
  request,
  onChange,
  onError,
}) {
  let serverFrame = null;
  let supported = false;
  let unsupported = false;
  let itemRevsSupported = false;
  const itemRevs = new Map();
  const sseChangedIds = new Set();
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

  const syncItemRevsFromPayload = (raw) => {
    if (!raw || typeof raw !== 'object') return;
    if (raw.item_revs && typeof raw.item_revs === 'object' && !Array.isArray(raw.item_revs)) {
      itemRevsSupported = true;
      itemRevs.clear();
      sseChangedIds.clear();
      for (const [k, v] of Object.entries(raw.item_revs)) {
        const sid = String(k ?? '').trim();
        if (sid && Number.isInteger(v) && v >= 0) {
          itemRevs.set(sid, v);
        }
      }
    }
  };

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
      itemRevsSupported,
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
        if (frame.seq === previous.seq) {
          if (source === 'get' || source === 'put' || source === 'conflict') {
            syncItemRevsFromPayload(rawFrame);
          }
          return false;
        }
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
    if (source === 'sse' && previous) {
      const prevSet = new Set(previous.conversation_ids);
      const nextSet = new Set(frame.conversation_ids);
      for (const id of prevSet) {
        if (!nextSet.has(id)) sseChangedIds.add(id);
      }
      for (const id of nextSet) {
        if (!prevSet.has(id)) sseChangedIds.add(id);
      }
    } else if (source === 'get' || source === 'put' || source === 'conflict') {
      syncItemRevsFromPayload(rawFrame);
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
    includeItemRevs = true,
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
          includeItemRevs,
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
              includeItemRevs,
            });
          }
          if (
            !confirmRollback &&
            startRollbackGen === rollbackGen &&
            serverFrame &&
            normalizedRaw.epoch === serverFrame.epoch &&
            normalizedRaw.seq > serverFrame.seq
          ) {
            accept(raw, { allowEpochChange: false, allowRollback: false, source: 'get' });
            return { status: 'applied', frame: serverFrame, opStatus, error: null };
          }
          if (
            serverFrame &&
            normalizedRaw.epoch === serverFrame.epoch &&
            normalizedRaw.seq === serverFrame.seq
          ) {
            syncItemRevsFromPayload(raw);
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
        const applied = accept(raw, {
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
    const liveEntry = unknownOps.get(sid);
    if (!liveEntry || liveEntry.opId !== entry.opId) {
      return { status: 'settled', frame: serverFrame };
    }

    const opStatus = res.opStatus;
    if (opStatus && typeof opStatus === 'object') {
      if (opStatus.status === 'applied') {
        // Strict 3-field receipt verification: op_id + conversation_id + archived direction!
        if (!verifyAppliedReceipt(opStatus, entry)) {
          if (!silentOnNotFound) {
            const mismatchErr = new Error(
              '服务端返回的操作回执与当前请求不匹配，结果仍不确定，请刷新核对列表。',
            );
            mismatchErr.resultUnknown = true;
            mismatchErr.receiptMismatch = true;
            onError?.(mismatchErr);
          }
          return { status: 'mismatch', frame: serverFrame, opStatus };
        }
        unknownOps.delete(sid);
        emit();
        if (serverFrame && serverFrame.conversation_ids.includes(sid) !== entry.archived) {
          onError?.(createAuthoritativeConflictError(entry.archived));
        }
        return { status: 'applied', frame: serverFrame, opStatus };
      }
      if (opStatus.status === 'not_found' && opStatus.op_id === entry.opId) {
        // Honest explanation: not_found does NOT prove non-execution (may still be in flight OR evicted).
        if (!silentOnNotFound) {
          const infoErr = new Error(
            '服务端当前回执窗口内未查到该操作（可能未送达、仍在处理中，或已超过保留期被淘汰）。请核对当前列表状态后再决定是否点击「忽略」。',
          );
          infoErr.resultUnknown = true;
          infoErr.opNotFound = true;
          onError?.(infoErr);
        }
        return { status: 'not_found', frame: serverFrame, opStatus };
      }
    }

    // Old server without op_status receipt support: NEVER auto-claim or enable retry!
    if (!silentOnNotFound) {
      const infoErr = new Error(
        '旧版服务端不支持操作回执查询，已禁用重试；已刷新当前列表，请核对后点击「忽略」。',
      );
      infoErr.resultUnknown = true;
      infoErr.receiptUnsupported = true;
      onError?.(infoErr);
    }
    return { status: 'receipt_unsupported', frame: serverFrame };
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
        // Refresh stale item_rev ONLY when SSE mutated this specific ID since our last HTTP GET/PUT.
        if (itemRevsSupported && sseChangedIds.has(current.id)) {
          const preSync = await refreshInternal({ silentOnError: true, includeItemRevs: true });
          if (disposed || preSync.status === 'aborted') break;
          if (preSync.status === 'failed') {
            if (pending[0] === current) pending.shift();
            emit();
            onError?.(preSync.error);
            current.reject(preSync.error);
            continue;
          }
          if (serverFrame && serverFrame.conversation_ids.includes(current.id) === current.archived) {
            // Already in desired state after SSE refresh — don't send redundant stale PUT!
            if (pending[0] === current) pending.shift();
            emit();
            current.resolve(serverFrame);
            continue;
          }
        }

        current.baseEpoch = serverFrame?.epoch;
        current.baseSeq = serverFrame ? serverFrame.seq : -1;
        const expectedItemRev = itemRevsSupported ? (itemRevs.get(current.id) ?? 0) : undefined;
        const startReadId = latestRead;

        try {
          const raw = await request(
            {
              id: current.id,
              archived: current.archived,
              op_id: current.opId,
              ...(expectedItemRev !== undefined ? { expected_item_rev: expectedItemRev } : {}),
            },
            { signal: abortController?.signal },
          );
          if (disposed) break;
          if (!validArchiveFrame(raw)) {
            throw new Error('归档接口返回了无效数据，请重试。');
          }
          const putFrame = normalizeArchiveFrame(raw);
          let postPutOutcome = 'resolved'; // 'resolved' | 'unknown'
          let postPutUnknownErr = null;

          if (!serverFrame) {
            accept(raw, { allowEpochChange: true, allowRollback: false, source: 'put' });
          } else if (putFrame.epoch === serverFrame.epoch) {
            accept(raw, { allowEpochChange: false, allowRollback: false, source: 'put' });
          } else if (latestRead === startReadId) {
            // No concurrent GET raced with this epoch-changing PUT -> single-tx PUT 200 OK is authoritative.
            accept(raw, { allowEpochChange: true, allowRollback: true, source: 'put' });
          } else {
            // A concurrent GET started while this epoch-changing PUT was in flight!
            if (latestRefreshRun) {
              await latestRefreshRun;
              if (disposed) break;
            }
            if (serverFrame && serverFrame.epoch === '0' && putFrame.epoch !== '0') {
              // Concurrent GET returned stale initial 0/0 before our first archive committed new_epoch/1!
              accept(raw, { allowEpochChange: true, allowRollback: true, source: 'put' });
            } else if (serverFrame && putFrame.epoch === serverFrame.epoch) {
              accept(raw, { allowEpochChange: false, allowRollback: false, source: 'put' });
            } else {
              // Genuine non-0/0 epoch race: issue ONE fresh post-PUT authoritative GET ?op_id=... to
              // distinguish Success vs Authoritative Conflict vs Unknown cleanly!
              const followUp = await refreshInternal({
                silentOnError: true,
                confirmRollback: true,
                opId: current.opId,
                includeItemRevs: true,
              });
              if (disposed || followUp.status === 'aborted') break;
              if (followUp.status === 'failed') {
                postPutOutcome = 'unknown';
                postPutUnknownErr = followUp.error;
              } else if (
                followUp.status === 'applied' &&
                serverFrame &&
                (serverFrame.epoch === putFrame.epoch ||
                  verifyAppliedReceipt(followUp.opStatus, current))
              ) {
                postPutOutcome = 'resolved';
              } else {
                // Foreign unrelated epoch where receipt was not confirmed -> honestly Unknown!
                postPutOutcome = 'unknown';
              }
            }
          }

          if (pending[0] === current) pending.shift();

          if (postPutOutcome === 'unknown') {
            unknownOps.set(current.id, {
              id: current.id,
              archived: current.archived,
              opId: current.opId,
              baseEpoch: current.baseEpoch,
              baseSeq: current.baseSeq,
            });
            emit();
            const unknownErr = createUnknownOutcomeError(
              postPutUnknownErr,
              current.opId,
              '归档请求已返回，但并发对账未能确认最终版本，结果暂不确定。已禁用直接重试，请点击「查询状态」核实。',
            );
            onError?.(unknownErr);
            current.reject(unknownErr);
            continue;
          }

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

          if (Number(error?.status) === 409) {
            // Per-conversation item_rev precondition conflict: server rejected stale write without mutating!
            if (error?.conflictSnapshot && validArchiveFrame(error.conflictSnapshot)) {
              accept(error.conflictSnapshot, {
                allowEpochChange: true,
                allowRollback: false,
                source: 'conflict',
              });
            } else {
              emit();
              void refreshInternal({ silentOnError: true, includeItemRevs: true });
            }
            const conflictErr = createAuthoritativeConflictError(
              current.archived,
              error?.conflictMessage || '该对话归档状态已在服务端更新，已同步最新状态，请确认后再操作',
            );
            conflictErr.status = 409;
            conflictErr.itemRevConflict = true;
            onError?.(conflictErr);
            current.reject(conflictErr);
          } else if (isDefinitiveClientRejection(error)) {
            emit();
            onError?.(error);
            current.reject(error);
          } else if (error?.name === 'AbortError' && abortController?.signal?.aborted) {
            const dispErr = new Error('归档会话已切换');
            dispErr.disposed = true;
            current.reject(dispErr);
          } else {
            // Ambiguous timeout / disconnect / 5xx: server may still be executing PUT!
            // Record in-memory as resultUnknown; NEVER auto-retry and NEVER allow blind same-ID retry!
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

  return {
    start() {
      return refresh({ silentOnError: true, includeItemRevs: true }).catch(() => null);
    },
    refresh,
    receive,
    setArchived(id, archived) {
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
      // Forbid retrying or stacking writes on an item whose previous outcome is still unknown!
      if (unknownOps.has(sid)) {
        const err = new Error(
          '该对话上次操作结果未知，已禁用直接重试。请先点击「查询状态」核实，或核对当前列表后点击「忽略」再操作。',
        );
        err.resultUnknown = true;
        err.retryBlocked = true;
        onError?.(err);
        return Promise.reject(err);
      }
      const desired = Boolean(archived);
      const opId = makeOpId();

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
    },
    checkUnknownOp,
    dismissUnknownOp(id) {
      const sid = String(id ?? '').trim();
      if (!sid || !unknownOps.has(sid)) return;
      unknownOps.delete(sid);
      emit();
    },
    clearConversation(id) {
      const sid = String(id ?? '').trim();
      if (!sid) return;
      itemRevs.delete(sid);
      sseChangedIds.delete(sid);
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
      itemRevs.clear();
      sseChangedIds.clear();
      for (let i = 0; i < dropped.length; i += 1) {
        const err = new Error('归档会话已切换');
        err.disposed = true;
        dropped[i].reject(err);
      }
    },
  };
}

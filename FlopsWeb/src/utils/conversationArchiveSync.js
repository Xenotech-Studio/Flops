/**
 * Account-scoped conversation archive sync engine (FlopsWeb).
 *
 * Protocol guarantees:
 * - Strict snapshot validation (`conversation_ids: string[]`, `seq: int >= 0`, `epoch?: non-empty string`).
 * - Real SSE connection identity (`connectionId`) tracks first-valid-frame detection per transport
 *   connection; malformed frames never consume the marker and duplicate `inbox_snapshot` frames on
 *   the same connection never reset it.
 * - Suspected rollback (`seq < serverFrame.seq` on a connection's first valid frame) or `epoch`
 *   change NEVER rolls back directly from an SSE frame: it triggers a fresh post-frame confirmation
 *   `GET` recording `frameRevision` at start. If a newer frame advances `frameRevision` while that
 *   confirmation `GET` is in flight, the stale `GET` result is discarded (and re-queried if
 *   rollback/epoch ambiguity remains).
 * - Internal read results distinguish genuine authoritative responses (`applied`) from superseded,
 *   discarded, aborted, unsupported, or failed reads — a superseded read whose replacement fails
 *   (e.g. 503) NEVER falls back to cached `serverFrame`.
 * - Post-PUT completion (both direct adoption and confirm-GET) strictly distinguishes three outcomes:
 *   1. `confirmed`: final accepted authoritative snapshot covers `putFrame` (`epoch === putFrame.epoch &&
 *      seq >= putFrame.seq`) AND target membership matches `archived` -> resolves cleanly.
 *   2. `conflict`: authoritative snapshot covers `putFrame` (`epoch === putFrame.epoch && seq >= putFrame.seq`)
 *      AND explicitly contradicts `archived` -> converges UI to authoritative `serverFrame` (no stale
 *      `unconfirmedOps`), surfaces error via `onError`, and rejects with `authoritativeConflict: true`.
 *   3. `unknown`: confirmation failed (`503`/network/superseded) or only saw an older/other epoch ->
 *      tracks in `unconfirmedOps` (rejects with `confirmationPending: true`, never navigates) and
 *      avoids exposing potentially-archived items into the active list until server truth arrives.
 */

const UNSUPPORTED_STATUSES = new Set([404, 405, 501]);
const DEFAULT_CONFIRM_RETRY_DELAYS_MS = [250, 750, 1500];
const MAX_RECONFIRM_ATTEMPTS = 3;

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

export function projectArchiveIds(baseIds, pending) {
  const next = Array.isArray(baseIds) ? [...baseIds] : [];
  for (let i = 0; i < pending.length; i += 1) {
    const change = pending[i];
    const sid = String(change?.id ?? '').trim();
    if (!sid) continue;
    const idx = next.indexOf(sid);
    if (change.archived) {
      if (idx === -1) next.unshift(sid);
    } else if (idx !== -1) {
      next.splice(idx, 1);
    }
  }
  return next;
}

export function createArchiveHttpError(status, message) {
  const err = new Error(message || `归档同步失败 (${status})`);
  err.status = status;
  return err;
}

function isFrameConfirmedForOp(frame, op) {
  if (!frame || !op?.putFrame) return false;
  if (frame.epoch !== op.putFrame.epoch) return false;
  if (frame.seq < op.putFrame.seq) return false;
  return frame.conversation_ids.includes(op.id) === op.archived;
}

function isDefinitiveAuthoritativeConflict(frame, op) {
  if (!frame || !op?.putFrame) return false;
  if (frame.epoch !== op.putFrame.epoch) return false;
  if (frame.seq < op.putFrame.seq) return false;
  return frame.conversation_ids.includes(op.id) !== op.archived;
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

export function createConversationArchiveSync({
  request,
  onChange,
  onError,
  confirmRetryDelaysMs = DEFAULT_CONFIRM_RETRY_DELAYS_MS,
}) {
  let serverFrame = null;
  let supported = false;
  let unsupported = false;
  let pending = [];
  let unconfirmedOps = [];
  let pendingConfirmTrigger = null;
  let sending = false;
  let disposed = false;
  let rollbackGen = 0;
  let frameRevision = 0;
  let lastAcceptedMeta = { source: null, connectionId: null };
  let latestRead = 0;
  let latestRefreshRun = null;
  let rollbackConfirmMinReadId = 0;
  let retryWake = null;
  const seenConnectionIds = new Set();
  const abortController = typeof AbortController !== 'undefined' ? new AbortController() : null;

  const wakeRetryWait = () => {
    if (retryWake) {
      const fn = retryWake;
      retryWake = null;
      fn();
    }
  };

  const sleepForRetry = (ms) =>
    new Promise((resolve) => {
      if (disposed) {
        resolve();
        return;
      }
      const timer = setTimeout(() => {
        if (retryWake === wake) retryWake = null;
        resolve();
      }, Math.max(0, Number(ms) || 0));
      const wake = () => {
        clearTimeout(timer);
        resolve();
      };
      retryWake = wake;
    });

  const pruneResolvedUnconfirmedOps = () => {
    if (!serverFrame || unconfirmedOps.length === 0) return false;
    const before = unconfirmedOps.length;
    unconfirmedOps = unconfirmedOps.filter(
      (op) =>
        !isFrameConfirmedForOp(serverFrame, op) &&
        !isDefinitiveAuthoritativeConflict(serverFrame, op),
    );
    if (unconfirmedOps.length === 0) {
      pendingConfirmTrigger = null;
    }
    return unconfirmedOps.length !== before;
  };

  const computeProjectedIds = () => {
    const baseIds = serverFrame ? serverFrame.conversation_ids : [];
    // Privacy-preserving projection for genuinely unknown state:
    // - Unconfirmed archives (`archived: true`) and unconfirmed unarchives whose pre-op state
    //   was archived (`keepHiddenWhileUnknown: true`) stay projected into `archiveIds` EVEN IF
    //   the base `serverFrame` later switches to a different empty epoch (e.g. e3/0), avoiding
    //   exposing a conversation whose unarchive has not been confirmed.
    const safeUnconfirmedProjections = unconfirmedOps
      .filter((op) => op.keepHiddenWhileUnknown)
      .map((op) => ({ id: op.id, archived: true }));
    const safePendingProjections = pending.map((op) => {
      if (op.archived === false && op.confirmUncertain && op.keepHiddenWhileUnknown) {
        return { id: op.id, archived: true };
      }
      return op;
    });
    const projectedOps =
      safeUnconfirmedProjections.length > 0
        ? [...safeUnconfirmedProjections, ...safePendingProjections]
        : safePendingProjections;
    return supported ? projectArchiveIds(baseIds, projectedOps) : [];
  };

  const emit = () => {
    if (disposed) return;
    const baseIds = serverFrame ? serverFrame.conversation_ids : [];
    const allTrackedOps = unconfirmedOps.length > 0 ? [...unconfirmedOps, ...pending] : pending;
    const archiveIds = computeProjectedIds();
    onChange?.({
      archiveIds,
      archivedIds: new Set(archiveIds),
      serverArchiveIds: supported ? [...baseIds] : [],
      supported,
      unsupported,
      seq: serverFrame ? serverFrame.seq : -1,
      epoch: serverFrame?.epoch,
      pendingIds: new Set(allTrackedOps.map((p) => p.id)),
      unconfirmedIds: new Set(unconfirmedOps.map((p) => p.id)),
    });
  };

  const accept = (rawFrame, { allowRollback = false, source = 'unknown', connectionId = null } = {}) => {
    if (disposed || !validArchiveFrame(rawFrame)) return false;
    const frame = normalizeArchiveFrame(rawFrame);
    const previous = serverFrame;
    const isRollbackOrEpochSwitch = Boolean(
      previous && (previous.epoch !== frame.epoch || frame.seq < previous.seq),
    );
    if (
      !allowRollback &&
      previous &&
      (previous.epoch !== frame.epoch || frame.seq <= previous.seq)
    ) {
      return false;
    }
    if (isRollbackOrEpochSwitch) {
      rollbackGen += 1;
    }
    serverFrame = frame;
    frameRevision += 1;
    lastAcceptedMeta = { source, connectionId };
    supported = true;
    unsupported = false;
    pruneResolvedUnconfirmedOps();
    wakeRetryWait();
    emit();
    return true;
  };

  const shouldReconfirmAfterDiscard = (confirmTrigger) => {
    if (!confirmTrigger || !serverFrame) return false;
    if (confirmTrigger.forceReconfirm) return true;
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
  } = {}) => {
    if (disposed) return Promise.resolve({ status: 'aborted', frame: null, error: null });
    const effectiveConfirmRollback = confirmRollback || Boolean(pendingConfirmTrigger);
    const effectiveTrigger = confirmTrigger || pendingConfirmTrigger;
    const readId = ++latestRead;
    if (effectiveConfirmRollback) {
      rollbackConfirmMinReadId = readId;
    }
    const startRollbackGen = rollbackGen;
    const startFrameRevision = frameRevision;

    const run = (async () => {
      try {
        const raw = await request(undefined, { signal: abortController?.signal });
        if (disposed) return { status: 'aborted', frame: null, error: null };
        if (!validArchiveFrame(raw)) {
          const err = new Error('归档接口返回了无效数据，请重试。');
          if (!silentOnError) onError?.(err);
          return { status: 'failed', frame: null, error: err };
        }
        const normalizedRaw = normalizeArchiveFrame(raw);
        const isLatestRead = readId === latestRead;
        const canConfirmRollback =
          rollbackConfirmMinReadId > 0 &&
          readId >= rollbackConfirmMinReadId &&
          isLatestRead;
        const frameAdvancedDuringRead = frameRevision !== startFrameRevision;

        if (!isLatestRead) {
          if (latestRefreshRun && latestRefreshRun !== run) {
            return await latestRefreshRun;
          }
          return { status: 'superseded', frame: null, error: null };
        }

        if (frameAdvancedDuringRead) {
          if (canConfirmRollback) {
            rollbackConfirmMinReadId = 0;
          }
          if (
            effectiveConfirmRollback &&
            confirmAttempt < MAX_RECONFIRM_ATTEMPTS &&
            shouldReconfirmAfterDiscard(effectiveTrigger)
          ) {
            return await refreshInternal({
              silentOnError,
              confirmRollback: true,
              confirmTrigger: effectiveTrigger,
              confirmAttempt: confirmAttempt + 1,
            });
          }
          if (
            !effectiveConfirmRollback &&
            startRollbackGen === rollbackGen &&
            serverFrame &&
            normalizedRaw.epoch === serverFrame.epoch &&
            normalizedRaw.seq > serverFrame.seq
          ) {
            accept(normalizedRaw, { allowRollback: false, source: 'get' });
            return { status: 'applied', frame: serverFrame, error: null };
          }
          return { status: 'discarded', frame: null, error: null };
        }

        if (canConfirmRollback) {
          rollbackConfirmMinReadId = 0;
        }
        const changedEpoch = Boolean(serverFrame && serverFrame.epoch !== normalizedRaw.epoch);
        if (startRollbackGen !== rollbackGen && !canConfirmRollback) {
          return { status: 'discarded', frame: null, error: null };
        }
        const allowRollback = canConfirmRollback || (changedEpoch && isLatestRead);
        const applied = accept(normalizedRaw, { allowRollback, source: 'get' });
        if (!applied) {
          const pruned = pruneResolvedUnconfirmedOps();
          if (pruned) emit();
        }
        return { status: 'applied', frame: normalizedRaw, error: null };
      } catch (error) {
        if (disposed || error?.name === 'AbortError') {
          return { status: 'aborted', frame: null, error };
        }
        if (isArchiveUnsupportedStatus(error?.status)) {
          if (!serverFrame) {
            supported = false;
            unsupported = true;
            emit();
          }
          return { status: 'unsupported', frame: null, error };
        }
        if (!silentOnError) onError?.(error);
        return { status: 'failed', frame: null, error };
      } finally {
        if (latestRefreshRun === run) {
          latestRefreshRun = null;
        }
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
    return serverFrame;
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
      accept(rawFrame, { allowRollback: false, source: 'sse', connectionId: connId });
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
      accept(rawFrame, { allowRollback: false, source: 'sse', connectionId: connId });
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

  const confirmPutAfterResponse = async (current) => {
    const putFrame = current.putFrame;
    const retries = Array.isArray(confirmRetryDelaysMs)
      ? confirmRetryDelaysMs
      : DEFAULT_CONFIRM_RETRY_DELAYS_MS;
    let lastErr = null;

    for (let attempt = 0; attempt <= retries.length; attempt += 1) {
      if (disposed) return { outcome: 'aborted', error: null };
      if (isFrameConfirmedForOp(serverFrame, current)) {
        return { outcome: 'confirmed', error: null };
      }
      if (isDefinitiveAuthoritativeConflict(serverFrame, current)) {
        return { outcome: 'conflict', error: createAuthoritativeConflictError(current.archived) };
      }

      const res = await refreshInternal({
        silentOnError: true,
        confirmRollback: true,
        confirmTrigger: {
          epoch: putFrame.epoch,
          seq: putFrame.seq,
          forceReconfirm: true,
        },
      });
      if (disposed || res.status === 'aborted') {
        return { outcome: 'aborted', error: res.error };
      }
      if (res.status === 'applied') {
        if (isFrameConfirmedForOp(res.frame, current)) {
          return { outcome: 'confirmed', error: null };
        }
        if (isDefinitiveAuthoritativeConflict(res.frame, current)) {
          return { outcome: 'conflict', error: createAuthoritativeConflictError(current.archived) };
        }
        // Authoritative GET returned an older/different epoch that does not yet cover putFrame:
        // state is still genuinely unknown; mark uncertain and retry.
        lastErr = new Error('归档状态尚未同步到最新版本，请稍后重试');
      } else if (isFrameConfirmedForOp(serverFrame, current)) {
        return { outcome: 'confirmed', error: null };
      } else if (isDefinitiveAuthoritativeConflict(serverFrame, current)) {
        return { outcome: 'conflict', error: createAuthoritativeConflictError(current.archived) };
      } else if (res.status === 'failed') {
        lastErr = res.error;
      } else {
        lastErr = res.error || new Error('归档状态确认被中断，请稍后重试');
      }

      if (!current.confirmUncertain) {
        current.confirmUncertain = true;
        emit();
      }
      if (attempt < retries.length && !disposed) {
        await sleepForRetry(retries[attempt]);
      }
    }

    return { outcome: 'unknown', error: lastErr || new Error('归档状态确认失败，请稍后重试') };
  };

  const settleConflict = (current, conflictErr) => {
    if (pending[0] === current) pending.shift();
    unconfirmedOps = unconfirmedOps.filter((op) => op.id !== current.id);
    if (unconfirmedOps.length === 0) pendingConfirmTrigger = null;
    emit();
    const err = conflictErr || createAuthoritativeConflictError(current.archived);
    onError?.(err);
    current.reject(err);
  };

  const settleUnknown = (current, unknownErr) => {
    if (pending[0] === current) pending.shift();
    const keepHiddenWhileUnknown = Boolean(current.archived || current.preOpArchived);
    unconfirmedOps = [
      ...unconfirmedOps.filter((op) => op.id !== current.id),
      {
        id: current.id,
        archived: current.archived,
        putFrame: current.putFrame,
        keepHiddenWhileUnknown,
      },
    ];
    pendingConfirmTrigger = {
      epoch: current.putFrame.epoch,
      seq: current.putFrame.seq,
      forceReconfirm: true,
    };
    emit();
    const finalErr =
      unknownErr || new Error('归档状态暂未确认，已保留当前状态等待对账，请稍后重试');
    finalErr.confirmationPending = true;
    if (finalErr?.name !== 'AbortError') {
      onError?.(finalErr);
    }
    current.reject(finalErr);
  };

  const drain = async () => {
    if (sending || disposed) return;
    sending = true;
    try {
      while (pending.length > 0 && !disposed) {
        const current = pending[0];
        const opRollbackGen = rollbackGen;
        // Record whether this item was hidden/archived before this op executes (including any prior
        // unconfirmed hidden guard), so switching serverFrame to an unrelated empty epoch (e.g. e3/0)
        // during an unknown unarchive NEVER exposes it back into the active list.
        if (current.preOpArchived === undefined) {
          const prevUnconf = unconfirmedOps.find((op) => op.id === current.id);
          current.preOpArchived = Boolean(
            serverFrame?.conversation_ids.includes(current.id) || prevUnconf?.keepHiddenWhileUnknown,
          );
          current.keepHiddenWhileUnknown = Boolean(current.archived || current.preOpArchived);
        }
        try {
          const raw = await request(
            { id: current.id, archived: current.archived },
            { signal: abortController?.signal },
          );
          if (disposed) break;
          if (!validArchiveFrame(raw)) {
            throw new Error('归档接口返回了无效数据，请重试。');
          }
          const putFrame = normalizeArchiveFrame(raw);
          current.putSucceeded = true;
          current.putFrame = putFrame;

          const sameEpoch = !serverFrame || serverFrame.epoch === putFrame.epoch;
          const rollbackHappenedDuringPut = rollbackGen !== opRollbackGen;
          const putMatchesDesired = putFrame.conversation_ids.includes(current.id) === current.archived;
          const canAdoptDirectly =
            putMatchesDesired &&
            sameEpoch &&
            (!rollbackHappenedDuringPut || !serverFrame || putFrame.seq > serverFrame.seq);

          if (canAdoptDirectly) {
            accept(putFrame, { allowRollback: false, source: 'put' });
            // Always verify the FINAL accepted serverFrame satisfies both version AND target
            // membership (handles same-epoch SSE e1/7 negating in-flight PUT e1/6!).
            if (isFrameConfirmedForOp(serverFrame, current)) {
              if (pending[0] === current) pending.shift();
              unconfirmedOps = unconfirmedOps.filter((op) => op.id !== current.id);
              if (unconfirmedOps.length === 0) pendingConfirmTrigger = null;
              emit();
              current.resolve(serverFrame);
              continue;
            }
            if (isDefinitiveAuthoritativeConflict(serverFrame, current)) {
              settleConflict(current, createAuthoritativeConflictError(current.archived));
              continue;
            }
          }

          const { outcome, error: confirmErr } = await confirmPutAfterResponse(current);
          if (disposed || outcome === 'aborted') break;
          if (outcome === 'confirmed') {
            if (pending[0] === current) pending.shift();
            unconfirmedOps = unconfirmedOps.filter((op) => op.id !== current.id);
            if (unconfirmedOps.length === 0) pendingConfirmTrigger = null;
            emit();
            current.resolve(serverFrame);
          } else if (outcome === 'conflict') {
            settleConflict(current, confirmErr);
          } else {
            settleUnknown(current, confirmErr);
          }
        } catch (error) {
          if (disposed) break;
          if (pending[0] === current) pending.shift();
          emit();
          if (error?.name !== 'AbortError') {
            onError?.(error);
          }
          current.reject(error);
          const status = error?.status;
          if (error?.name !== 'AbortError' && status !== 400 && status !== 404 && status !== 422) {
            await refreshInternal({ silentOnError: true });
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
      return refresh({ silentOnError: true }).catch(() => null);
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
      const priorHidden = Boolean(
        unconfirmedOps.some((op) => op.id === sid && op.keepHiddenWhileUnknown),
      );
      if (unconfirmedOps.some((op) => op.id === sid)) {
        unconfirmedOps = unconfirmedOps.filter((op) => op.id !== sid);
      }
      return new Promise((resolve, reject) => {
        const preOpArchived =
          pending.length === 0
            ? Boolean(serverFrame?.conversation_ids.includes(sid) || priorHidden)
            : undefined;
        pending.push({
          id: sid,
          archived: Boolean(archived),
          resolve,
          reject,
          putSucceeded: false,
          putFrame: null,
          confirmUncertain: false,
          preOpArchived,
          keepHiddenWhileUnknown:
            preOpArchived === undefined ? Boolean(archived) : Boolean(archived || preOpArchived),
        });
        emit();
        void drain();
      });
    },
    dispose() {
      disposed = true;
      rollbackGen += 1;
      wakeRetryWait();
      try {
        abortController?.abort();
      } catch {
        /* ignore */
      }
      const dropped = pending;
      pending = [];
      unconfirmedOps = [];
      pendingConfirmTrigger = null;
      for (let i = 0; i < dropped.length; i += 1) {
        const err = new Error('归档会话已切换');
        err.disposed = true;
        dropped[i].reject(err);
      }
    },
  };
}

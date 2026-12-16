/**
 * Account-scoped conversation archive sync engine (FlopsWeb).
 *
 * Unified safety invariant:
 * - Unarchive (`archived: false`) NEVER exposes a previously hidden conversation into the active
 *   list until the server explicitly confirms the operation, returns a definitive authoritative
 *   conflict, or the conversation is deleted.
 * - Hidden protection (`unconfirmedOps` + per-op `inFlightKeepHidden`) is independent of the
 *   optimistic `pending` queue and is projected atomically inside `computeProjectedIds()` on EVERY
 *   `emit()` (including mid-flight `accept()` of a foreign empty epoch like `e3/0`).
 * - Enqueueing or failing a new operation (e.g. `422` / `500` / network error) NEVER deletes an
 *   existing unconfirmed protection guard.
 * - Minimal unconfirmed guard records (`{ id, archived, putFrame: { epoch, seq }, keepHidden }`)
 *   are persisted per `accountScopeKey` (`origin|/api|userId`) under `flops_archive_unconfirmed_v1:<scope>`
 *   (zero titles or message data), hydrated on first paint for same-account re-entry/cold start,
 *   never leaked across accounts, cleaned on explicit delete, and unlocked ONLY on explicit
 *   confirmation or definitive authoritative conflict.
 */

const UNSUPPORTED_STATUSES = new Set([404, 405, 501]);
const DEFAULT_CONFIRM_RETRY_DELAYS_MS = [250, 750, 1500];
const MAX_RECONFIRM_ATTEMPTS = 3;

export const UNCONFIRMED_ARCHIVE_STORAGE_PREFIX = 'flops_archive_unconfirmed_v1:';

function defaultStorage() {
  try {
    return typeof window !== 'undefined' ? window.localStorage : null;
  } catch {
    return null;
  }
}

export function readPersistedUnconfirmedArchives(accountScopeKey, storage = defaultStorage()) {
  const scope = String(accountScopeKey || '').trim();
  if (!scope || !storage || typeof storage.getItem !== 'function') return [];
  try {
    const raw = storage.getItem(`${UNCONFIRMED_ARCHIVE_STORAGE_PREFIX}${scope}`);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const seen = new Set();
    const out = [];
    for (let i = 0; i < parsed.length; i += 1) {
      const item = parsed[i];
      const id = String(item?.id ?? '').trim();
      if (!id || seen.has(id)) continue;
      if (typeof item?.archived !== 'boolean') continue;
      if (!Number.isInteger(item?.seq) || item.seq < 0) continue;
      if (item?.epoch !== undefined && (typeof item.epoch !== 'string' || item.epoch.trim().length === 0)) {
        continue;
      }
      seen.add(id);
      out.push({
        id,
        archived: item.archived,
        putFrame: {
          conversation_ids: item.archived ? [id] : [],
          epoch: item.epoch,
          seq: item.seq,
        },
        keepHidden: Boolean(item.keepHidden),
      });
    }
    return out;
  } catch {
    return [];
  }
}

export function writePersistedUnconfirmedArchives(accountScopeKey, ops, storage = defaultStorage()) {
  const scope = String(accountScopeKey || '').trim();
  if (!scope || !storage || typeof storage.setItem !== 'function') return;
  const key = `${UNCONFIRMED_ARCHIVE_STORAGE_PREFIX}${scope}`;
  try {
    if (!Array.isArray(ops) || ops.length === 0) {
      if (typeof storage.removeItem === 'function') {
        storage.removeItem(key);
      } else {
        storage.setItem(key, '[]');
      }
      return;
    }
    const serialized = ops.map((op) => ({
      id: op.id,
      archived: Boolean(op.archived),
      ...(op.putFrame?.epoch !== undefined ? { epoch: op.putFrame.epoch } : {}),
      seq: op.putFrame?.seq ?? 0,
      keepHidden: Boolean(op.keepHidden),
    }));
    storage.setItem(key, JSON.stringify(serialized));
  } catch {
    /* ignore quota / private mode */
  }
}

export function removePersistedUnconfirmedArchive(accountScopeKey, id, storage = defaultStorage()) {
  const scope = String(accountScopeKey || '').trim();
  const sid = String(id ?? '').trim();
  if (!scope || !sid) return;
  const existing = readPersistedUnconfirmedArchives(scope, storage);
  if (!existing.some((op) => op.id === sid)) return;
  writePersistedUnconfirmedArchives(
    scope,
    existing.filter((op) => op.id !== sid),
    storage,
  );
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
  accountScopeKey = '',
  storage = defaultStorage(),
}) {
  const scopeKey = String(accountScopeKey || '').trim();
  let serverFrame = null;
  let supported = false;
  let unsupported = false;
  let pending = [];
  let unconfirmedOps = scopeKey ? readPersistedUnconfirmedArchives(scopeKey, storage) : [];
  let pendingConfirmTrigger =
    unconfirmedOps.length > 0
      ? {
          epoch: unconfirmedOps[unconfirmedOps.length - 1].putFrame?.epoch,
          seq: unconfirmedOps[unconfirmedOps.length - 1].putFrame?.seq ?? 0,
          forceReconfirm: true,
        }
      : null;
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

  const persistUnconfirmed = () => {
    if (!scopeKey) return;
    writePersistedUnconfirmedArchives(scopeKey, unconfirmedOps, storage);
  };

  const syncPendingConfirmTrigger = () => {
    if (unconfirmedOps.length === 0) {
      pendingConfirmTrigger = null;
    } else {
      const latest = unconfirmedOps[unconfirmedOps.length - 1];
      pendingConfirmTrigger = {
        epoch: latest.putFrame?.epoch,
        seq: latest.putFrame?.seq ?? 0,
        forceReconfirm: true,
      };
    }
  };

  const hasHiddenUnconfirmedGuard = (sid) =>
    unconfirmedOps.some((op) => op.id === sid && op.keepHidden);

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
    if (unconfirmedOps.length !== before) {
      syncPendingConfirmTrigger();
      persistUnconfirmed();
      return true;
    }
    return false;
  };

  /**
   * Single atomic projection invariant:
   * - Authoritative `serverFrame` (when supported) is the base.
   * - Independent persisted/settled `unconfirmedOps` with `keepHidden` ALWAYS stay in `archiveIds`
   *   (including on first paint before `start()` resolves or when `serverFrame` switches to an
   *   unrelated empty epoch like `e3/0`).
   * - In-flight `pending` ops ONLY add hidden protection (`op.archived === true` OR an in-flight
   *   unarchive whose item was hidden before the op, `op.inFlightKeepHidden === true`).
   * - Unarchive NEVER removes an item from `archiveIds` until explicitly confirmed!
   */
  const computeProjectedIds = () => {
    const baseIds = supported && serverFrame ? serverFrame.conversation_ids : [];
    const hiddenAdditions = [];
    for (let i = 0; i < unconfirmedOps.length; i += 1) {
      if (unconfirmedOps[i].keepHidden) {
        hiddenAdditions.push({ id: unconfirmedOps[i].id, archived: true });
      }
    }
    for (let i = 0; i < pending.length; i += 1) {
      const op = pending[i];
      if (op.archived || op.inFlightKeepHidden) {
        hiddenAdditions.push({ id: op.id, archived: true });
      }
    }
    return projectArchiveIds(baseIds, hiddenAdditions);
  };

  const emit = () => {
    if (disposed) return;
    const baseIds = supported && serverFrame ? serverFrame.conversation_ids : [];
    const allTrackedOps = unconfirmedOps.length > 0 ? [...unconfirmedOps, ...pending] : pending;
    const archiveIds = computeProjectedIds();
    onChange?.({
      archiveIds,
      archivedIds: new Set(archiveIds),
      serverArchiveIds: [...baseIds],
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
        lastErr = new Error('归档状态暂未确认，已保留当前状态等待对账，请稍后重试');
      } else if (isFrameConfirmedForOp(serverFrame, current)) {
        return { outcome: 'confirmed', error: null };
      } else if (isDefinitiveAuthoritativeConflict(serverFrame, current)) {
        return { outcome: 'conflict', error: createAuthoritativeConflictError(current.archived) };
      } else if (res.status === 'failed') {
        lastErr = res.error;
      } else {
        lastErr = res.error || new Error('归档状态暂未确认，已保留当前状态等待对账，请稍后重试');
      }

      if (attempt < retries.length && !disposed) {
        await sleepForRetry(retries[attempt]);
      }
    }

    return {
      outcome: 'unknown',
      error: lastErr || new Error('归档状态暂未确认，已保留当前状态等待对账，请稍后重试'),
    };
  };

  const unlockUnconfirmedForId = (sid) => {
    const before = unconfirmedOps.length;
    unconfirmedOps = unconfirmedOps.filter((op) => op.id !== sid);
    if (unconfirmedOps.length !== before) {
      syncPendingConfirmTrigger();
      persistUnconfirmed();
    }
  };

  const settleConfirmed = (current) => {
    if (pending[0] === current) pending.shift();
    unlockUnconfirmedForId(current.id);
    emit();
    current.resolve(serverFrame);
  };

  const settleConflict = (current, conflictErr) => {
    if (pending[0] === current) pending.shift();
    unlockUnconfirmedForId(current.id);
    emit();
    const err = conflictErr || createAuthoritativeConflictError(current.archived);
    onError?.(err);
    current.reject(err);
  };

  const settleUnknown = (current, unknownErr) => {
    if (pending[0] === current) pending.shift();
    const priorKeepHidden = hasHiddenUnconfirmedGuard(current.id);
    const keepHidden = Boolean(current.archived || current.inFlightKeepHidden || priorKeepHidden);
    unconfirmedOps = [
      ...unconfirmedOps.filter((op) => op.id !== current.id),
      {
        id: current.id,
        archived: current.archived,
        putFrame: current.putFrame,
        keepHidden,
      },
    ];
    syncPendingConfirmTrigger();
    persistUnconfirmed();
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
        // Re-evaluate hidden guard from authoritative serverFrame + existing unconfirmedOps right
        // as this op becomes active (after any prior queued ops have already settled).
        if (!current.archived) {
          current.inFlightKeepHidden = Boolean(
            serverFrame?.conversation_ids.includes(current.id) ||
              hasHiddenUnconfirmedGuard(current.id),
          );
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
            if (isFrameConfirmedForOp(serverFrame, current)) {
              settleConfirmed(current);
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
            settleConfirmed(current);
          } else if (outcome === 'conflict') {
            settleConflict(current, confirmErr);
          } else {
            settleUnknown(current, confirmErr);
          }
        } catch (error) {
          if (disposed) break;
          // Failed PUT (e.g. 422 / 500 / network): NEVER delete pre-existing unconfirmedOps!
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
      // If hydrated persisted guards exist for this account, emit first-paint protection right away
      // before network resolves, then reconcile against server.
      if (unconfirmedOps.length > 0) {
        emit();
      }
      return refresh({ silentOnError: true }).catch(() => null);
    },
    refresh,
    receive,
    clearConversation(id) {
      const sid = String(id ?? '').trim();
      if (!sid) return;
      for (let i = 0; i < pending.length; i += 1) {
        if (pending[i].id === sid) {
          pending[i].inFlightKeepHidden = false;
        }
      }
      unlockUnconfirmedForId(sid);
      emit();
    },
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
      // NEVER delete pre-existing unconfirmedOps on enqueue!
      // Only explicit confirmation, authoritative conflict, or delete may unlock a guard.
      const isHiddenNow = Boolean(
        serverFrame?.conversation_ids.includes(sid) || hasHiddenUnconfirmedGuard(sid),
      );
      return new Promise((resolve, reject) => {
        pending.push({
          id: sid,
          archived: Boolean(archived),
          resolve,
          reject,
          putSucceeded: false,
          putFrame: null,
          inFlightKeepHidden: !archived && isHiddenNow,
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
      // NOTE: Do NOT wipe persisted unconfirmedOps from storage on dispose so same-account
      // reload / re-entry restores protection on frame 0! Clear in-memory refs only.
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

/**
 * Account-scoped conversation archive sync engine (FlopsWeb).
 *
 * Protocol guarantees:
 * - Strict snapshot validation (`conversation_ids: string[]`, `seq: int >= 0`, `epoch?: string`).
 * - Real SSE connection identity (`connectionId`) tracks first-valid-frame detection per transport
 *   connection; malformed frames never consume the marker and duplicate `inbox_snapshot` frames on
 *   the same connection never reset it.
 * - Suspected rollback (`seq < serverFrame.seq` on a connection's first valid frame) or `epoch`
 *   change NEVER rolls back directly from an SSE frame: it triggers a fresh post-frame confirmation
 *   `GET` recording the snapshot `frameRevision` at request start. If a newer frame advances
 *   `frameRevision` while that confirmation `GET` is in flight, the stale `GET` result is discarded
 *   (and re-confirmed with a fresh `GET` if rollback/epoch ambiguity remains).
 * - In-flight `PUT` across normal reconnects is never dropped. If `PUT` succeeds on the current
 *   matching epoch with a newer `seq` (or same epoch without rollback), it is adopted directly;
 *   otherwise (cross-epoch or post-rollback older/equal `seq`) the optimistic state is kept pending
 *   while confirmation `GET` runs with automatic retry, resolving only after confirmation succeeds.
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
  let latestRefreshPromise = null;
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

  const pruneSatisfiedUnconfirmedOps = () => {
    if (!serverFrame || unconfirmedOps.length === 0) return;
    unconfirmedOps = unconfirmedOps.filter(
      (op) => !(op.putFrame && serverFrame.epoch === op.putFrame.epoch && serverFrame.seq >= op.putFrame.seq),
    );
    if (unconfirmedOps.length === 0) {
      pendingConfirmTrigger = null;
    }
  };

  const emit = () => {
    if (disposed) return;
    const baseIds = serverFrame ? serverFrame.conversation_ids : [];
    const projectedOps = unconfirmedOps.length > 0 ? [...unconfirmedOps, ...pending] : pending;
    const archiveIds = supported ? projectArchiveIds(baseIds, projectedOps) : [];
    onChange?.({
      archiveIds,
      archivedIds: new Set(archiveIds),
      serverArchiveIds: supported ? [...baseIds] : [],
      supported,
      unsupported,
      seq: serverFrame ? serverFrame.seq : -1,
      epoch: serverFrame?.epoch,
      pendingIds: new Set(projectedOps.map((p) => p.id)),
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
    pruneSatisfiedUnconfirmedOps();
    wakeRetryWait();
    emit();
    return true;
  };

  const shouldReconfirmAfterDiscard = (confirmTrigger) => {
    if (!confirmTrigger || !serverFrame) return false;
    if (confirmTrigger.forceReconfirm) return true;
    if (confirmTrigger.epoch !== serverFrame.epoch) return true;
    if (confirmTrigger.seq < serverFrame.seq) {
      // If the newer frame that superseded this confirmation GET came from the SAME SSE
      // connection that sent the lower-seq first frame, that connection has already progressed
      // forward past the stale frame and no rollback occurred.
      const sameSseConnProgressed =
        lastAcceptedMeta.source === 'sse' &&
        confirmTrigger.connectionId !== undefined &&
        confirmTrigger.connectionId !== null &&
        lastAcceptedMeta.connectionId === confirmTrigger.connectionId;
      return !sameSseConnProgressed;
    }
    return false;
  };

  const refresh = ({
    silentOnError = false,
    confirmRollback = false,
    confirmTrigger = null,
    confirmAttempt = 0,
  } = {}) => {
    if (disposed) return Promise.resolve(null);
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
        if (disposed) return null;
        if (!validArchiveFrame(raw)) {
          const err = new Error('归档接口返回了无效数据，请重试。');
          if (!silentOnError) onError?.(err);
          throw err;
        }
        const isLatestRead = readId === latestRead;
        const canConfirmRollback =
          rollbackConfirmMinReadId > 0 &&
          readId >= rollbackConfirmMinReadId &&
          isLatestRead;
        const frameAdvancedDuringRead = frameRevision !== startFrameRevision;

        // If a newer read is already in flight, wait for the superseding read to land.
        if (!isLatestRead && latestRefreshPromise && latestRefreshPromise !== run) {
          return await latestRefreshPromise.catch(() => serverFrame);
        }

        // Finding 1: If a newer frame advanced serverFrame while this GET was in flight
        // (e.g. GET seq=5 -> delayed SSE seq=4 triggers confirm GET -> SSE seq=6 arrives ->
        // confirm GET returns seq=5), discard this stale GET result so it can NEVER roll back
        // the newer frame. If rollback/epoch ambiguity still remains, trigger a fresh GET.
        if (frameAdvancedDuringRead) {
          if (canConfirmRollback) {
            rollbackConfirmMinReadId = 0;
          }
          if (
            effectiveConfirmRollback &&
            confirmAttempt < MAX_RECONFIRM_ATTEMPTS &&
            shouldReconfirmAfterDiscard(effectiveTrigger)
          ) {
            return await refresh({
              silentOnError,
              confirmRollback: true,
              confirmTrigger: effectiveTrigger,
              confirmAttempt: confirmAttempt + 1,
            });
          }
          // Non-rollback reads started after the latest rollback can still advance strictly forward on the same epoch.
          if (
            !effectiveConfirmRollback &&
            startRollbackGen === rollbackGen &&
            serverFrame &&
            raw.epoch === serverFrame.epoch &&
            raw.seq > serverFrame.seq
          ) {
            accept(raw, { allowRollback: false, source: 'get' });
          }
          return serverFrame;
        }

        if (canConfirmRollback) {
          rollbackConfirmMinReadId = 0;
        }
        const changedEpoch = Boolean(serverFrame && serverFrame.epoch !== raw.epoch);
        // An older GET started before a newer read cannot decide an epoch switch or rollback.
        if ((changedEpoch || (serverFrame && raw.seq < serverFrame.seq)) && !isLatestRead) {
          return serverFrame;
        }
        // An older GET started before an already-confirmed rollback cannot overwrite post-rollback state.
        if (startRollbackGen !== rollbackGen && !canConfirmRollback) {
          return serverFrame;
        }
        const allowRollback = canConfirmRollback || (changedEpoch && isLatestRead);
        if (allowRollback && unconfirmedOps.length > 0) {
          unconfirmedOps = [];
          pendingConfirmTrigger = null;
        }
        const applied = accept(raw, { allowRollback, source: 'get' });
        if (!applied && allowRollback && unconfirmedOps.length === 0) {
          // Even when frame matched serverFrame (no-op accept), emit if unconfirmedOps were cleared.
          emit();
        }
        return serverFrame;
      } catch (error) {
        if (disposed || error?.name === 'AbortError') return null;
        if (isArchiveUnsupportedStatus(error?.status)) {
          if (!serverFrame) {
            supported = false;
            unsupported = true;
            emit();
          }
          return null;
        }
        if (!silentOnError) onError?.(error);
        throw error;
      } finally {
        if (latestRefreshPromise === run) {
          latestRefreshPromise = null;
        }
      }
    })();
    latestRefreshPromise = run;
    return run;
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
      void refresh({
        silentOnError: true,
        confirmRollback: true,
        confirmTrigger: { epoch: rawFrame.epoch, seq: rawFrame.seq, connectionId: connId },
      }).catch(() => {});
      return;
    }
    if (rawFrame.seq > serverFrame.seq) {
      accept(rawFrame, { allowRollback: false, source: 'sse', connectionId: connId });
      return;
    }
    if (rawFrame.seq < serverFrame.seq && isFirstValidOnConn) {
      // Never roll back directly from a potentially delayed SSE first frame;
      // confirm via a fresh GET started after this frame arrived.
      void refresh({
        silentOnError: true,
        confirmRollback: true,
        confirmTrigger: { epoch: rawFrame.epoch, seq: rawFrame.seq, connectionId: connId },
      }).catch(() => {});
    }
  };

  const confirmPutAfterResponse = async (current) => {
    const putFrame = current.putFrame;
    const retries = Array.isArray(confirmRetryDelaysMs)
      ? confirmRetryDelaysMs
      : DEFAULT_CONFIRM_RETRY_DELAYS_MS;
    let lastErr = null;

    for (let attempt = 0; attempt <= retries.length; attempt += 1) {
      if (disposed) return { confirmed: false, error: null };
      if (serverFrame && serverFrame.epoch === putFrame.epoch && serverFrame.seq >= putFrame.seq) {
        return { confirmed: true, error: null };
      }
      try {
        const confirmedFrame = await refresh({
          silentOnError: true,
          confirmRollback: true,
          confirmTrigger: {
            epoch: putFrame.epoch,
            seq: putFrame.seq,
            forceReconfirm: true,
          },
        });
        if (disposed) return { confirmed: false, error: null };
        if (confirmedFrame && validArchiveFrame(confirmedFrame)) {
          return { confirmed: true, error: null };
        }
        lastErr = new Error('归档状态确认失败，请稍后重试');
      } catch (err) {
        if (disposed || err?.name === 'AbortError') return { confirmed: false, error: err };
        lastErr = err;
      }
      if (attempt < retries.length && !disposed) {
        await sleepForRetry(retries[attempt]);
      }
    }

    return { confirmed: false, error: lastErr || new Error('归档状态确认失败，请稍后重试') };
  };

  const drain = async () => {
    if (sending || disposed) return;
    sending = true;
    try {
      while (pending.length > 0 && !disposed) {
        const current = pending[0];
        const opRollbackGen = rollbackGen;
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
          // Finding 2: Adopt PUT response directly when current epoch matches and either
          // no rollback happened during PUT or PUT's seq is strictly newer than serverFrame.
          const canAdoptDirectly =
            sameEpoch &&
            (!rollbackHappenedDuringPut || !serverFrame || putFrame.seq > serverFrame.seq);

          if (canAdoptDirectly) {
            accept(putFrame, { allowRollback: false, source: 'put' });
            if (pending[0] === current) pending.shift();
            emit();
            current.resolve(serverFrame);
          } else {
            // Cross-epoch or post-rollback older/equal seq: keep optimistic state in pending,
            // retry confirmation GET on transient errors (e.g. 503), and ONLY resolve on success.
            const { confirmed, error: confirmErr } = await confirmPutAfterResponse(current);
            if (disposed) break;
            if (confirmed) {
              if (pending[0] === current) pending.shift();
              emit();
              current.resolve(serverFrame);
            } else {
              // Confirmation exhausted retries: keep optimistic state projected as unconfirmed
              // (never withdraw optimistically or falsely resolve success / trigger navigation).
              if (pending[0] === current) pending.shift();
              unconfirmedOps = [
                ...unconfirmedOps.filter((op) => op.id !== current.id),
                { id: current.id, archived: current.archived, putFrame },
              ];
              pendingConfirmTrigger = {
                epoch: putFrame.epoch,
                seq: putFrame.seq,
                forceReconfirm: true,
              };
              emit();
              const finalErr = confirmErr || new Error('归档状态确认失败，请稍后重试');
              finalErr.confirmationPending = true;
              if (finalErr?.name !== 'AbortError') {
                onError?.(finalErr);
              }
              current.reject(finalErr);
            }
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
            try {
              await refresh({ silentOnError: true });
            } catch {
              /* already surfaced error above */
            }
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
      // Replacing any previous unconfirmed projection for the same id with the new user intent.
      if (unconfirmedOps.some((op) => op.id === sid)) {
        unconfirmedOps = unconfirmedOps.filter((op) => op.id !== sid);
      }
      return new Promise((resolve, reject) => {
        pending.push({
          id: sid,
          archived: Boolean(archived),
          resolve,
          reject,
          putSucceeded: false,
          putFrame: null,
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

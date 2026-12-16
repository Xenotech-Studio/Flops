/**
 * Account-scoped conversation archive sync engine (Web).
 *
 * Server contract:
 *   GET /api/user/conversation-archives
 *     -> { conversation_ids: string[], epoch: string, seq: number }
 *   PUT /api/user/conversation-archives/{conversation_id}  body: { archived: boolean }
 *     -> { conversation_ids: string[], epoch: string, seq: number }
 *   SSE /api/conversations/inbox/stream
 *     -> { type: 'conversation_archives', conversation_ids: string[], epoch: string, seq: number }
 *
 * Protocol guarantees:
 * - Mutations execute serially and project optimistically over the last accepted server snapshot.
 * - First-frame detection is bound to the real SSE connection identity (`connectionId`) and ONLY
 *   consumed by a valid archive frame (duplicate `inbox_snapshot` or malformed frames never reset
 *   or consume it).
 * - A lower `seq` on a connection's first valid archive frame or any `epoch` change NEVER rolls
 *   back directly; instead it issues a fresh post-frame GET to distinguish a delayed SSE first
 *   frame (e.g. GET seq=5 before SSE first frame seq=4) from a real server rollback/epoch reset.
 * - In-flight PUT responses across a normal SSE reconnect are never dropped. If a confirmed
 *   rollback or epoch transition happened while PUT was in flight, a fresh post-PUT GET confirms
 *   authoritative server truth before releasing the pending projection.
 * - Legacy servers returning HTTP 404/405/501 on GET degrade cleanly (`supported=false`,
 *   `unsupported=true`) without surfacing errors.
 * - Disposing on logout/account switch aborts all in-flight HTTP requests via AbortController and
 *   drops all delayed responses and queued writes.
 */

export function isArchiveUnsupportedStatus(status) {
  return status === 404 || status === 405 || status === 501;
}

export function validArchiveFrame(frame) {
  if (!frame || typeof frame !== 'object') return false;
  if (!Array.isArray(frame.conversation_ids)) return false;
  for (let i = 0; i < frame.conversation_ids.length; i += 1) {
    const id = frame.conversation_ids[i];
    if (typeof id !== 'string' || !id.trim()) return false;
  }
  if (!Number.isSafeInteger(frame.seq) || frame.seq < 0) return false;
  if (frame.epoch !== undefined && (typeof frame.epoch !== 'string' || frame.epoch.length === 0)) {
    return false;
  }
  return true;
}

function normalizeArchiveFrame(frame) {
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

export function projectArchiveIds(baseIds, pendingOps) {
  const next = Array.isArray(baseIds) ? [...baseIds] : [];
  for (let i = 0; i < pendingOps.length; i += 1) {
    const op = pendingOps[i];
    const id = op.id;
    const idx = next.indexOf(id);
    if (op.archived) {
      if (idx < 0) next.unshift(id);
    } else if (idx >= 0) {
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

export function createConversationArchiveSync({ request, onChange, onError }) {
  let serverFrame = null;
  let supported = false;
  let unsupported = false;
  let pending = [];
  let sending = false;
  let disposed = false;
  let rollbackGen = 0;
  let latestRead = 0;
  let latestRefreshPromise = null;
  let rollbackConfirmMinReadId = 0;
  const seenConnectionIds = new Set();
  const abortController = typeof AbortController !== 'undefined' ? new AbortController() : null;

  const emit = () => {
    if (disposed) return;
    const baseIds = serverFrame ? serverFrame.conversation_ids : [];
    const archiveIds = supported ? projectArchiveIds(baseIds, pending) : [];
    onChange?.({
      archiveIds,
      archivedIds: new Set(archiveIds),
      serverArchiveIds: supported ? [...baseIds] : [],
      supported,
      unsupported,
      seq: serverFrame ? serverFrame.seq : -1,
      epoch: serverFrame?.epoch,
      pendingIds: new Set(pending.map((p) => p.id)),
    });
  };

  const accept = (rawFrame, { allowRollback = false } = {}) => {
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
    supported = true;
    unsupported = false;
    emit();
    return true;
  };

  const refresh = ({ silentOnError = false, confirmRollback = false } = {}) => {
    if (disposed) return Promise.resolve(null);
    const readId = ++latestRead;
    if (confirmRollback) {
      rollbackConfirmMinReadId = readId;
    }
    const startRollbackGen = rollbackGen;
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
        if (canConfirmRollback) {
          rollbackConfirmMinReadId = 0;
        }
        const changedEpoch = Boolean(serverFrame && serverFrame.epoch !== raw.epoch);
        // If a newer read is already in flight (e.g. SSE triggered a confirmation GET while
        // drain()'s post-PUT GET was running), wait for the superseding read to land so we
        // never return stale pre-switch serverFrame and shift optimistic pending ops early.
        if (!isLatestRead && latestRefreshPromise && latestRefreshPromise !== run) {
          return await latestRefreshPromise.catch(() => serverFrame);
        }
        // An older GET started before a newer read cannot decide an epoch switch or rollback.
        if ((changedEpoch || (serverFrame && raw.seq < serverFrame.seq)) && !isLatestRead) {
          return serverFrame;
        }
        // An older GET started before an already-confirmed rollback cannot overwrite post-rollback state.
        if (startRollbackGen !== rollbackGen && !canConfirmRollback) {
          return serverFrame;
        }
        accept(raw, { allowRollback: canConfirmRollback || (changedEpoch && isLatestRead) });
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
    let isFirstValidOnConn = false;
    if (hasConnId) {
      const cid = options.connectionId;
      if (!seenConnectionIds.has(cid)) {
        isFirstValidOnConn = true;
        if (seenConnectionIds.size >= 64) {
          const oldest = seenConnectionIds.values().next().value;
          seenConnectionIds.delete(oldest);
        }
        seenConnectionIds.add(cid);
      }
    }

    if (!serverFrame) {
      accept(rawFrame, { allowRollback: false });
      return;
    }
    if (rawFrame.epoch !== serverFrame.epoch) {
      void refresh({ silentOnError: true, confirmRollback: true }).catch(() => {});
      return;
    }
    if (rawFrame.seq > serverFrame.seq) {
      accept(rawFrame, { allowRollback: false });
      return;
    }
    if (rawFrame.seq < serverFrame.seq && isFirstValidOnConn) {
      // Never roll back directly from a potentially delayed SSE first frame;
      // confirm via a fresh GET started after this frame arrived.
      void refresh({ silentOnError: true, confirmRollback: true }).catch(() => {});
    }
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
          const epochChanged = Boolean(serverFrame && raw.epoch !== serverFrame.epoch);
          const rollbackHappenedDuringPut = rollbackGen !== opRollbackGen;
          if (epochChanged || rollbackHappenedDuringPut) {
            // Keep current op projected while confirming authoritative post-PUT server state.
            try {
              await refresh({ silentOnError: true, confirmRollback: true });
            } catch {
              /* best-effort reconciliation */
            }
            if (disposed) break;
          } else {
            accept(raw, { allowRollback: false });
          }
          if (pending[0] === current) pending.shift();
          emit();
          current.resolve(serverFrame);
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
      return new Promise((resolve, reject) => {
        pending.push({ id: sid, archived: Boolean(archived), resolve, reject });
        emit();
        void drain();
      });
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
      for (let i = 0; i < dropped.length; i += 1) {
        const err = new Error('归档会话已切换');
        err.disposed = true;
        dropped[i].reject(err);
      }
    },
  };
}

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
 * Guarantees:
 * - Mutations execute serially in click order and project optimistically over the last
 *   accepted server snapshot, so an SSE/HTTP echo from step N never visually undoes step N+1.
 * - HTTP and SSE share one (epoch, seq) guard; stale snapshots cannot roll back newer state.
 * - The first conversation_archives frame on a new SSE connection is authoritative (handles
 *   reconnects and server rollbacks) and fences older in-flight HTTP responses.
 * - Unexpected epoch transitions are confirmed via the latest GET before adoption.
 * - Legacy servers returning HTTP 404/405/501 on GET degrade cleanly (supported=false,
 *   unsupported=true) without surfacing an error or touching legacy localStorage.
 * - Disposing on logout/account switch drops all in-flight responses and clears pending writes.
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
  let generation = 0;
  let latestRead = 0;

  const emit = () => {
    if (disposed) return;
    const baseIds = serverFrame ? serverFrame.conversation_ids : [];
    const archiveIds = supported ? projectArchiveIds(baseIds, pending) : [];
    onChange?.({
      archiveIds,
      archivedIds: new Set(archiveIds),
      supported,
      unsupported,
      seq: serverFrame ? serverFrame.seq : -1,
      epoch: serverFrame?.epoch,
      pendingIds: new Set(pending.map((p) => p.id)),
    });
  };

  const accept = (rawFrame, authoritative = false) => {
    if (disposed || !validArchiveFrame(rawFrame)) return false;
    const frame = normalizeArchiveFrame(rawFrame);
    const previous = serverFrame;
    if (
      !authoritative &&
      previous &&
      (previous.epoch !== frame.epoch || previous.seq >= frame.seq)
    ) {
      return false;
    }
    if (authoritative) generation += 1;
    serverFrame = frame;
    supported = true;
    unsupported = false;
    emit();
    return true;
  };

  const refresh = async ({ silentOnError = false } = {}) => {
    if (disposed) return null;
    const gen = generation;
    const readId = ++latestRead;
    try {
      const raw = await request();
      if (disposed || gen !== generation) return null;
      if (!validArchiveFrame(raw)) {
        const err = new Error('归档接口返回了无效数据，请重试。');
        if (!silentOnError) onError?.(err);
        throw err;
      }
      const changedEpoch = Boolean(serverFrame && serverFrame.epoch !== raw.epoch);
      // A GET started before a newer read cannot decide which epoch is current.
      if (changedEpoch && readId !== latestRead) return serverFrame;
      accept(raw, changedEpoch || !serverFrame);
      return serverFrame;
    } catch (error) {
      if (disposed) return null;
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
    }
  };

  const receive = (rawFrame, { authoritative = false } = {}) => {
    if (disposed || !validArchiveFrame(rawFrame)) return;
    if (!authoritative && serverFrame && rawFrame.epoch !== serverFrame.epoch) {
      void refresh({ silentOnError: true }).catch(() => {});
      return;
    }
    accept(rawFrame, authoritative || !serverFrame);
  };

  const drain = async () => {
    if (sending || disposed) return;
    sending = true;
    try {
      while (pending.length > 0 && !disposed) {
        const current = pending[0];
        const gen = generation;
        try {
          const raw = await request({ id: current.id, archived: current.archived });
          if (disposed) break;
          if (!validArchiveFrame(raw)) {
            throw new Error('归档接口返回了无效数据，请重试。');
          }
          if (gen === generation) {
            if (serverFrame && raw.epoch !== serverFrame.epoch) {
              // Keep current op projected while confirming the new epoch via GET (zero UI flicker).
              try {
                await refresh({ silentOnError: true });
              } catch {
                /* best-effort; fallback below */
              }
              if (disposed) break;
            } else {
              accept(raw, !serverFrame);
            }
          }
          if (pending[0] === current) pending.shift();
          emit();
          current.resolve(serverFrame);
        } catch (error) {
          if (disposed) break;
          if (pending[0] === current) pending.shift();
          emit();
          onError?.(error);
          current.reject(error);
          const status = error?.status;
          if (status !== 400 && status !== 404 && status !== 422) {
            // Ambiguous network/5xx failure: reconcile with server truth.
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
      generation += 1;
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

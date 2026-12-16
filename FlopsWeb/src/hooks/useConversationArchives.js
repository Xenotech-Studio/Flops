import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  createArchiveHttpError,
  createConversationArchiveSync,
  readPersistedUnconfirmedArchives,
  removePersistedUnconfirmedArchive,
} from '../utils/conversationArchiveSync.js';
import {
  computeArchivePartitions,
  createEmptyAccountOverlay,
  readAccountLegacyOverlay,
  readLegacyRawArchivedIds,
  reconcileServerSnapshotIntoOverlay,
  recordAccountLegacyLocalArchive,
  recordAccountLegacyRestore,
} from '../utils/legacyArchiveOverlay.js';

const API_BASE = '/api';
const EMPTY_IDS = [];
const EMPTY_SET = new Set();

function makeComposedSignal(parentSignal, timeoutMs = 12000) {
  if (typeof AbortController === 'undefined') return { signal: parentSignal, cleanup: () => {} };
  const controller = new AbortController();
  let timer = null;
  const onParentAbort = () => {
    try { controller.abort(parentSignal?.reason); } catch { /* ignore */ }
  };
  if (parentSignal) {
    if (parentSignal.aborted) {
      onParentAbort();
      return { signal: controller.signal, cleanup: () => {} };
    }
    parentSignal.addEventListener('abort', onParentAbort, { once: true });
  }
  if (timeoutMs > 0) {
    timer = setTimeout(() => {
      const err = new Error('归档状态同步超时');
      err.name = 'TimeoutError';
      try { controller.abort(err); } catch { /* ignore */ }
    }, timeoutMs);
    if (typeof timer?.unref === 'function') timer.unref();
  }
  return {
    signal: controller.signal,
    cleanup: () => {
      if (timer != null) clearTimeout(timer);
      if (parentSignal) {
        try { parentSignal.removeEventListener('abort', onParentAbort); } catch { /* ignore */ }
      }
    },
  };
}

export function buildWebArchiveAccountKey({ authenticated, userId, serverOrigin }) {
  if (!authenticated) return '';
  const uid = userId != null ? String(userId).trim() : '';
  if (!uid) return '';
  const origin =
    typeof serverOrigin === 'string' && serverOrigin.trim()
      ? serverOrigin.trim().replace(/\/$/, '')
      : typeof window !== 'undefined' && window.location?.origin
        ? window.location.origin
        : '';
  return `${origin}|${API_BASE}|${uid}`;
}

/**
 * Account-scoped conversation archive state for FlopsWeb.
 *
 * - Syncs with GET/PUT `/api/user/conversation-archives` and inbox SSE `conversation_archives`.
 * - Non-destructive per-account overlay over legacy `flops_conversation_archived_ids`:
 *   - Read-only on `flops_conversation_archived_ids` (never overwritten, never deleted).
 *   - Persists per-account `observedServerIds` so cold-start reconciliation against the very first
 *     server snapshot automatically suppresses any legacy item restored/deleted on another device.
 *   - Unobserved legacy items (never seen on server) stay out of the active list and surface
 *     explicitly in `legacyPendingIds` once `archiveSupported === true`, allowing the user to
 *     explicitly sync-archive to the account or restore to the active list without auto-PUT.
 */
export function useConversationArchives({
  authenticated,
  userId,
  getAuthHeaders,
  ownedConversationIds = EMPTY_SET,
  serverOrigin,
}) {
  const [serverSnapshot, setServerSnapshot] = useState(null);
  const [overlayState, setOverlayState] = useState(null);
  const [errorState, setErrorState] = useState(null);

  const syncEntryRef = useRef(null);
  const startPromiseRef = useRef(null);
  const getAuthHeadersRef = useRef(getAuthHeaders);

  useEffect(() => {
    getAuthHeadersRef.current = getAuthHeaders;
  }, [getAuthHeaders]);

  const accountKey = buildWebArchiveAccountKey({ authenticated, userId, serverOrigin });

  // Read-only view of legacy localStorage key (re-checked per account transition, never mutated).
  const legacyRawIds = useMemo(() => {
    if (!accountKey) return EMPTY_SET;
    return readLegacyRawArchivedIds();
  }, [accountKey]);

  const activeOverlay = useMemo(() => {
    if (!accountKey) return createEmptyAccountOverlay();
    if (overlayState && overlayState.accountKey === accountKey) return overlayState.overlay;
    return readAccountLegacyOverlay(accountKey);
  }, [accountKey, overlayState]);

  const activeOverlayRef = useRef(activeOverlay);
  const legacyRawIdsRef = useRef(legacyRawIds);
  useEffect(() => {
    activeOverlayRef.current = activeOverlay;
  }, [activeOverlay]);
  useEffect(() => {
    legacyRawIdsRef.current = legacyRawIds;
  }, [legacyRawIds]);

  useEffect(() => {
    if (!authenticated || !accountKey) {
      syncEntryRef.current = null;
      startPromiseRef.current = null;
      return undefined;
    }

    let cancelled = false;
    // Always load fresh per-account persisted overlay (including observedServerIds) for cold-start reconciliation.
    const initialPersistedOverlay = readAccountLegacyOverlay(accountKey);
    activeOverlayRef.current = initialPersistedOverlay;

    const sync = createConversationArchiveSync({
      accountScopeKey: accountKey,
      request: async (change, { signal } = {}) => {
        const headers = { ...(getAuthHeadersRef.current?.() || {}) };
        if (change) headers['Content-Type'] = 'application/json';
        const suffix = change ? `/${encodeURIComponent(change.id)}` : '';
        const { signal: reqSignal, cleanup } = makeComposedSignal(signal, 12000);
        try {
          const res = await fetch(`${API_BASE}/user/conversation-archives${suffix}`, {
            method: change ? 'PUT' : 'GET',
            headers,
            signal: reqSignal,
            ...(change ? { body: JSON.stringify({ archived: change.archived }) } : {}),
          });
          if (!res.ok) {
            let detail = '';
            try {
              const body = await res.json();
              if (body && typeof body.detail === 'string') detail = body.detail;
            } catch {
              /* ignore non-JSON error body */
            }
            throw createArchiveHttpError(
              res.status,
              detail ? `归档同步失败（${res.status}）：${detail}` : `归档同步失败（${res.status}）`,
            );
          }
          return res.json();
        } catch (err) {
          if (reqSignal?.aborted && reqSignal.reason?.name === 'TimeoutError') {
            throw reqSignal.reason;
          }
          throw err;
        } finally {
          cleanup();
        }
      },
      onChange: (next) => {
        if (cancelled) return;
        const nextServerIdSet = new Set(next.serverArchiveIds || []);
        if (next.supported) {
          const reconciled = reconcileServerSnapshotIntoOverlay({
            accountScopeKey: accountKey,
            nextServerIds: nextServerIdSet,
            legacyRawIds: legacyRawIdsRef.current,
            overlay: activeOverlayRef.current,
          });
          if (reconciled !== activeOverlayRef.current) {
            activeOverlayRef.current = reconciled;
            setOverlayState({ accountKey, overlay: reconciled });
          }
        }
        setServerSnapshot({
          accountKey,
          archiveIds: next.archiveIds,
          archivedIds: next.archivedIds,
          serverArchiveIds: nextServerIdSet,
          unconfirmedIds: next.unconfirmedIds || EMPTY_SET,
          supported: next.supported,
          unsupported: next.unsupported,
        });
        if (!next.unconfirmedIds || next.unconfirmedIds.size === 0) {
          setErrorState((prev) =>
            prev && prev.accountKey === accountKey && !prev.sticky ? null : prev,
          );
        }
      },
      onError: (err) => {
        if (cancelled || err?.disposed) return;
        const message =
          err?.name === 'TimeoutError'
            ? '归档状态同步超时，请稍后重试'
            : err?.message || '归档状态同步失败';
        setErrorState({ accountKey, message, sticky: Boolean(err?.persistenceFailed) });
      },
    });

    const entry = { accountKey, sync };
    syncEntryRef.current = entry;
    const startPromise = sync.start();
    startPromiseRef.current = startPromise;

    const refreshSilent = () => {
      if (cancelled || syncEntryRef.current !== entry) return;
      void sync.refresh({ silentOnError: true }).catch(() => {});
    };
    const onVisibilityChange = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'visible') {
        refreshSilent();
      }
    };

    if (typeof window !== 'undefined') {
      window.addEventListener('online', refreshSilent);
    }
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange);
    }

    return () => {
      cancelled = true;
      if (typeof window !== 'undefined') {
        window.removeEventListener('online', refreshSilent);
      }
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibilityChange);
      }
      sync.dispose();
      if (syncEntryRef.current === entry) {
        syncEntryRef.current = null;
        startPromiseRef.current = null;
      }
    };
  }, [authenticated, accountKey]);

  const activeServerSnapshot =
    serverSnapshot && serverSnapshot.accountKey === accountKey ? serverSnapshot : null;
  const archiveSupported = Boolean(activeServerSnapshot?.supported);
  const archiveUnsupported = Boolean(activeServerSnapshot?.unsupported);

  // Frame-0 synchronous hydration of persisted unconfirmed guards for this (account + server)
  // before the effect's sync.start() / initial GET settles. Never reads when accountKey is empty.
  const hydratedUnconfirmedOps = useMemo(
    () => (accountKey ? readPersistedUnconfirmedArchives(accountKey) : EMPTY_IDS),
    [accountKey],
  );
  const hydratedHiddenArchiveIds = useMemo(() => {
    if (hydratedUnconfirmedOps.length === 0) return EMPTY_IDS;
    const ids = [];
    for (let i = 0; i < hydratedUnconfirmedOps.length; i += 1) {
      if (hydratedUnconfirmedOps[i].keepHidden) ids.push(hydratedUnconfirmedOps[i].id);
    }
    return ids.length > 0 ? ids : EMPTY_IDS;
  }, [hydratedUnconfirmedOps]);
  const hydratedHiddenIdSet = useMemo(
    () => (hydratedHiddenArchiveIds.length > 0 ? new Set(hydratedHiddenArchiveIds) : EMPTY_SET),
    [hydratedHiddenArchiveIds],
  );
  const hydratedUnconfirmedIdSet = useMemo(
    () =>
      hydratedUnconfirmedOps.length > 0
        ? new Set(hydratedUnconfirmedOps.map((op) => op.id))
        : EMPTY_SET,
    [hydratedUnconfirmedOps],
  );

  const serverSnapshotRef = useRef(activeServerSnapshot);
  useEffect(() => {
    serverSnapshotRef.current = activeServerSnapshot;
  }, [activeServerSnapshot]);

  const projectedServerArchivedIds = activeServerSnapshot
    ? activeServerSnapshot.archivedIds
    : hydratedHiddenIdSet;
  const unconfirmedArchiveIds = activeServerSnapshot
    ? activeServerSnapshot.unconfirmedIds
    : hydratedUnconfirmedIdSet;

  const partitions = useMemo(
    () =>
      computeArchivePartitions({
        accountScopeKey: accountKey,
        serverArchivedIds: projectedServerArchivedIds,
        archiveSupported,
        ownedConversationIds,
        legacyRawIds,
        overlay: activeOverlay,
      }),
    [
      accountKey,
      projectedServerArchivedIds,
      archiveSupported,
      ownedConversationIds,
      legacyRawIds,
      activeOverlay,
    ],
  );

  const { effectiveArchivedIds, syncedArchivedIds, legacyPendingIds } = partitions;

  const effectiveArchiveIds = useMemo(() => {
    if (!accountKey || effectiveArchivedIds.size === 0) return EMPTY_IDS;
    const ordered = [];
    const seen = new Set();
    const serverList = activeServerSnapshot?.archiveIds || hydratedHiddenArchiveIds;
    for (let i = 0; i < serverList.length; i += 1) {
      const id = serverList[i];
      if (effectiveArchivedIds.has(id) && !seen.has(id)) {
        seen.add(id);
        ordered.push(id);
      }
    }
    for (const id of effectiveArchivedIds) {
      if (!seen.has(id)) {
        seen.add(id);
        ordered.push(id);
      }
    }
    return ordered;
  }, [accountKey, activeServerSnapshot?.archiveIds, hydratedHiddenArchiveIds, effectiveArchivedIds]);

  const setConversationArchived = useCallback(
    async (id, archived) => {
      const sid = String(id ?? '').trim();
      const entry = syncEntryRef.current;
      if (!sid || !accountKey || !entry || entry.accountKey !== accountKey) {
        const err = new Error('归档会话已切换');
        err.disposed = true;
        throw err;
      }
      setErrorState(null);

      // Wait for initial capability probe before deciding write path.
      if (!serverSnapshotRef.current?.supported && !serverSnapshotRef.current?.unsupported && startPromiseRef.current) {
        try {
          await startPromiseRef.current;
        } catch {
          /* ignore */
        }
        if (syncEntryRef.current !== entry) {
          const err = new Error('归档会话已切换');
          err.disposed = true;
          throw err;
        }
      }

      const snap = serverSnapshotRef.current;
      if (archived) {
        if (snap?.supported) {
          return entry.sync.setArchived(sid, true);
        }
        if (snap?.unsupported) {
          const nextOverlay = recordAccountLegacyLocalArchive(
            accountKey,
            sid,
            activeOverlayRef.current,
          );
          activeOverlayRef.current = nextOverlay;
          setOverlayState({ accountKey, overlay: nextOverlay });
          return null;
        }
        throw new Error('归档服务暂不可用，请稍后重试');
      }

      // Restore (archived === false)
      const isInServer = Boolean(snap?.archivedIds?.has(sid) || snap?.unconfirmedIds?.has(sid));
      if (isInServer && snap?.supported) {
        const res = await entry.sync.setArchived(sid, false);
        if (
          syncEntryRef.current === entry &&
          (legacyRawIdsRef.current.has(sid) || activeOverlayRef.current.localArchivedIds.has(sid))
        ) {
          const nextOverlay = recordAccountLegacyRestore(accountKey, sid, activeOverlayRef.current);
          activeOverlayRef.current = nextOverlay;
          setOverlayState({ accountKey, overlay: nextOverlay });
        }
        return res;
      }

      // Legacy-only or old-server restore: persist per-account dismissal without touching legacy key
      // or writing to the server unnecessarily.
      const nextOverlay = recordAccountLegacyRestore(accountKey, sid, activeOverlayRef.current);
      activeOverlayRef.current = nextOverlay;
      setOverlayState({ accountKey, overlay: nextOverlay });
      return null;
    },
    [accountKey],
  );

  /** Explicit user action: upload a legacy browser-local archive entry to the account. */
  const syncLegacyArchiveToServer = useCallback(
    async (id) => {
      const sid = String(id ?? '').trim();
      if (!sid) return null;
      return setConversationArchived(sid, true);
    },
    [setConversationArchived],
  );

  /** Explicit user action: dismiss a legacy browser-local archive entry back to active list. */
  const dismissLegacyArchive = useCallback(
    (id) => {
      const sid = String(id ?? '').trim();
      if (!sid || !accountKey) return;
      const nextOverlay = recordAccountLegacyRestore(accountKey, sid, activeOverlayRef.current);
      activeOverlayRef.current = nextOverlay;
      setOverlayState({ accountKey, overlay: nextOverlay });
    },
    [accountKey],
  );

  const syncAllLegacyArchivesToServer = useCallback(async () => {
    const ids = [...legacyPendingIds];
    for (let i = 0; i < ids.length; i += 1) {
      await setConversationArchived(ids[i], true);
    }
  }, [legacyPendingIds, setConversationArchived]);

  const dismissAllLegacyArchives = useCallback(() => {
    if (!accountKey) return;
    const ids = [...legacyPendingIds];
    let cur = activeOverlayRef.current;
    for (let i = 0; i < ids.length; i += 1) {
      cur = recordAccountLegacyRestore(accountKey, ids[i], cur);
    }
    activeOverlayRef.current = cur;
    setOverlayState({ accountKey, overlay: cur });
  }, [accountKey, legacyPendingIds]);

  const refreshArchives = useCallback(async () => {
    const entry = syncEntryRef.current;
    if (!entry || entry.accountKey !== accountKey) return null;
    return entry.sync.refresh({ silentOnError: true }).catch(() => null);
  }, [accountKey]);

  const applyArchiveFrame = useCallback((frame, meta = {}) => {
    const entry = syncEntryRef.current;
    if (!entry) return;
    if (meta && meta.accountKey && meta.accountKey !== entry.accountKey) return;
    entry.sync.receive(frame, { connectionId: meta?.connectionId });
  }, []);

  const clearDeletedConversationArchive = useCallback(
    (id) => {
      const sid = String(id ?? '').trim();
      if (!sid || !accountKey) return;
      const entry = syncEntryRef.current;
      if (entry && entry.accountKey === accountKey) {
        entry.sync.clearConversation(sid);
      } else {
        removePersistedUnconfirmedArchive(accountKey, sid);
      }
      if (legacyRawIdsRef.current.has(sid) || activeOverlayRef.current.localArchivedIds.has(sid)) {
        const nextOverlay = recordAccountLegacyRestore(accountKey, sid, activeOverlayRef.current);
        activeOverlayRef.current = nextOverlay;
        setOverlayState({ accountKey, overlay: nextOverlay });
      }
    },
    [accountKey],
  );

  const clearArchiveError = useCallback(() => setErrorState(null), []);

  const archiveError = errorState && errorState.accountKey === accountKey ? errorState.message : '';
  const canArchive = Boolean(accountKey && (archiveSupported || archiveUnsupported));
  const canOpenArchivedView = Boolean(
    accountKey && (canArchive || effectiveArchivedIds.size > 0 || unconfirmedArchiveIds.size > 0),
  );

  return {
    accountKey,
    archiveIds: effectiveArchiveIds,
    archivedIds: effectiveArchivedIds,
    syncedArchivedIds,
    legacyPendingIds,
    unconfirmedArchiveIds,
    serverArchivedIds: activeServerSnapshot ? activeServerSnapshot.archivedIds : hydratedHiddenIdSet,
    archiveSupported,
    archiveUnsupported,
    canArchive,
    canOpenArchivedView,
    legacyOverlay: activeOverlay,
    legacyRawIds,
    archiveError,
    clearArchiveError,
    setConversationArchived,
    syncLegacyArchiveToServer,
    dismissLegacyArchive,
    syncAllLegacyArchivesToServer,
    dismissAllLegacyArchives,
    refreshArchives,
    applyArchiveFrame,
    clearDeletedConversationArchive,
  };
}

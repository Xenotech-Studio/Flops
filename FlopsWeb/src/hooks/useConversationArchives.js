import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  createArchiveHttpError,
  createConversationArchiveSync,
} from '../utils/conversationArchiveSync.js';
import {
  computeEffectiveArchivedIds,
  createEmptyAccountOverlay,
  readAccountLegacyOverlay,
  readLegacyRawArchivedIds,
  reconcileServerRemovalsIntoOverlay,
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
 * - Preserves browser legacy `flops_conversation_archived_ids` UX non-destructively:
 *   - Read-only on `flops_conversation_archived_ids` (never overwritten, never deleted).
 *   - Only applies to conversation IDs verified as owned by the current authenticated account
 *     (`ownedConversationIds`), so first paint / slow GET / old servers never dump legacy
 *     archived chats into the active list and never leak across accounts or unknown sessions.
 *   - Restores persist per-account (`flops_conversation_legacy_archive_state_v1:<scope>`).
 *   - Never auto-PUTs legacy IDs to the server, preventing re-archiving records restored on
 *     other devices; cross-device server restores automatically suppress matching legacy entries.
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
  const prevServerIdsRef = useRef({ accountKey: '', ids: EMPTY_SET });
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
      prevServerIdsRef.current = { accountKey: '', ids: EMPTY_SET };
      return undefined;
    }

    let cancelled = false;
    prevServerIdsRef.current = { accountKey, ids: EMPTY_SET };

    const sync = createConversationArchiveSync({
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
          const prev = prevServerIdsRef.current;
          if (prev.accountKey === accountKey && prev.ids.size > 0) {
            const reconciled = reconcileServerRemovalsIntoOverlay({
              accountScopeKey: accountKey,
              previousServerIds: prev.ids,
              nextServerIds: nextServerIdSet,
              legacyRawIds: legacyRawIdsRef.current,
              overlay: activeOverlayRef.current,
            });
            if (reconciled !== activeOverlayRef.current) {
              activeOverlayRef.current = reconciled;
              setOverlayState({ accountKey, overlay: reconciled });
            }
          }
          prevServerIdsRef.current = { accountKey, ids: nextServerIdSet };
        }
        setServerSnapshot({
          accountKey,
          archiveIds: next.archiveIds,
          archivedIds: next.archivedIds,
          serverArchiveIds: nextServerIdSet,
          supported: next.supported,
          unsupported: next.unsupported,
        });
        setErrorState(null);
      },
      onError: (err) => {
        if (cancelled || err?.disposed) return;
        const message =
          err?.name === 'TimeoutError'
            ? '归档状态同步超时，请稍后重试'
            : err?.message || '归档状态同步失败';
        setErrorState({ accountKey, message });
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

  const serverSnapshotRef = useRef(activeServerSnapshot);
  useEffect(() => {
    serverSnapshotRef.current = activeServerSnapshot;
  }, [activeServerSnapshot]);

  const effectiveArchivedIds = useMemo(
    () =>
      computeEffectiveArchivedIds({
        accountScopeKey: accountKey,
        serverArchivedIds: activeServerSnapshot?.archivedIds,
        ownedConversationIds,
        legacyRawIds,
        overlay: activeOverlay,
      }),
    [accountKey, activeServerSnapshot?.archivedIds, ownedConversationIds, legacyRawIds, activeOverlay],
  );

  const effectiveArchiveIds = useMemo(() => {
    if (!accountKey || effectiveArchivedIds.size === 0) return EMPTY_IDS;
    const ordered = [];
    const seen = new Set();
    const serverList = activeServerSnapshot?.archiveIds || EMPTY_IDS;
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
  }, [accountKey, activeServerSnapshot?.archiveIds, effectiveArchivedIds]);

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

      // If initial capability probe is still in flight, wait for it before deciding write path
      // (only needed when neither supported nor unsupported has settled yet).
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
      const isInServer = Boolean(snap?.archivedIds?.has(sid));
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
      const nextOverlay = recordAccountLegacyRestore(accountKey, sid, activeOverlayRef.current);
      activeOverlayRef.current = nextOverlay;
      setOverlayState({ accountKey, overlay: nextOverlay });
      if (snap?.supported) {
        // Best-effort idempotent unarchive in case another device archived it concurrently
        void entry.sync.setArchived(sid, false).catch(() => {});
      }
      return null;
    },
    [accountKey],
  );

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

  const clearArchiveError = useCallback(() => setErrorState(null), []);

  const archiveError = errorState && errorState.accountKey === accountKey ? errorState.message : '';
  const canArchive = Boolean(accountKey && (archiveSupported || archiveUnsupported));
  const canOpenArchivedView = Boolean(accountKey && (canArchive || effectiveArchivedIds.size > 0));

  return {
    accountKey,
    archiveIds: effectiveArchiveIds,
    archivedIds: effectiveArchivedIds,
    serverArchivedIds: activeServerSnapshot ? activeServerSnapshot.archivedIds : EMPTY_SET,
    archiveSupported,
    archiveUnsupported,
    canArchive,
    canOpenArchivedView,
    legacyOverlay: activeOverlay,
    legacyRawIds,
    archiveError,
    clearArchiveError,
    setConversationArchived,
    refreshArchives,
    applyArchiveFrame,
  };
}

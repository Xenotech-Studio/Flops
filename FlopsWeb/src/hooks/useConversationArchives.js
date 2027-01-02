import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  createArchiveHttpError,
  createConversationArchiveSync,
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
      request: async (change, { signal, opId, includeItemRevs } = {}) => {
        const headers = { ...(getAuthHeadersRef.current?.() || {}) };
        if (change) headers['Content-Type'] = 'application/json';
        const suffix = change ? `/${encodeURIComponent(change.id)}` : '';
        const params = [];
        if (!change && includeItemRevs) params.push('include_item_revs=1');
        if (!change && opId) params.push(`op_id=${encodeURIComponent(opId)}`);
        const query = params.length > 0 ? `?${params.join('&')}` : '';
        const { signal: reqSignal, cleanup } = makeComposedSignal(signal, 12000);
        try {
          const res = await fetch(`${API_BASE}/user/conversation-archives${suffix}${query}`, {
            method: change ? 'PUT' : 'GET',
            headers,
            signal: reqSignal,
            ...(change
              ? {
                  body: JSON.stringify({
                    archived: change.archived,
                    ...(change.op_id ? { op_id: change.op_id } : {}),
                    ...(change.expected_item_rev !== undefined
                      ? { expected_item_rev: change.expected_item_rev }
                      : {}),
                  }),
                }
              : {}),
          });
          if (!res.ok) {
            let detail = '';
            let conflictSnapshot = null;
            let conflictMessage = '';
            let casGateMode = '';
            let casGateMessage = '';
            let archiveErrorCode = '';
            let archiveErrorMessage = '';
            let archiveSnapshot = null;
            try {
              const body = await res.json();
              if (body && typeof body.detail === 'string') {
                detail = body.detail;
              } else if (body && body.detail && typeof body.detail === 'object') {
                if (typeof body.detail.message === 'string') {
                  detail = body.detail.message;
                  conflictMessage = body.detail.message;
                  archiveErrorMessage = body.detail.message;
                }
                if (body.detail.snapshot && typeof body.detail.snapshot === 'object') {
                  conflictSnapshot = body.detail.snapshot;
                  archiveSnapshot = body.detail.snapshot;
                }
                if (typeof body.detail.code === 'string') {
                  archiveErrorCode = body.detail.code;
                }
                if (
                  body.detail.code === 'archive_cas_gate_not_enforced' &&
                  typeof body.detail.cas_gate_mode === 'string'
                ) {
                  casGateMode = body.detail.cas_gate_mode;
                  casGateMessage = typeof body.detail.message === 'string' ? body.detail.message : '';
                }
              }
            } catch {
              /* ignore non-JSON error body */
            }
            const extra = {};
            if (conflictSnapshot) extra.conflictSnapshot = conflictSnapshot;
            if (conflictMessage) extra.conflictMessage = conflictMessage;
            if (casGateMode) extra.casGateMode = casGateMode;
            if (casGateMessage) extra.casGateMessage = casGateMessage;
            if (archiveErrorCode) extra.archiveErrorCode = archiveErrorCode;
            if (archiveErrorMessage) extra.archiveErrorMessage = archiveErrorMessage;
            if (archiveSnapshot) extra.archiveSnapshot = archiveSnapshot;
            throw createArchiveHttpError(
              res.status,
              detail ? `归档同步失败（${res.status}）：${detail}` : `归档同步失败（${res.status}）`,
              Object.keys(extra).length > 0 ? extra : null,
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
          busyIds: next.busyIds || EMPTY_SET,
          unconfirmedIds: next.unconfirmedIds || EMPTY_SET,
          supported: next.supported,
          unsupported: next.unsupported,
          casCapability: next.casCapability || 'unknown',
          casGateMode: next.casGateMode || null,
          casSupported: Boolean(next.casSupported),
          legacyDegraded: Boolean(next.legacyDegraded),
          canWrite: Boolean(next.canWrite),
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
            ? '归档操作超时，结果暂不确定（服务端可能仍在处理）。请点击「查询状态」核实，系统不会自动重试以免覆盖并发操作。'
            : err?.message || '归档状态同步失败';
        setErrorState({
          accountKey,
          message,
          sticky: Boolean(
            err?.resultUnknown ||
            err?.authoritativeConflict ||
            err?.archiveUnpinFailed ||
            err?.archiveUnpinUnavailable,
          ),
        });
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

  const unconfirmedArchiveIds = activeServerSnapshot?.unconfirmedIds || EMPTY_SET;
  const busyArchiveIds = activeServerSnapshot?.busyIds || EMPTY_SET;

  const partitions = useMemo(
    () =>
      computeArchivePartitions({
        accountScopeKey: accountKey,
        serverArchivedIds: activeServerSnapshot?.archivedIds,
        archiveSupported,
        ownedConversationIds,
        legacyRawIds,
        overlay: activeOverlay,
      }),
    [
      accountKey,
      activeServerSnapshot?.archivedIds,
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

  /**
   * Fallback unpin ONLY when archiving against an older backend that returned PUT 200 without
   * server-side `unpinned` / `pins` coordination (or when preSync short-circuited an already-archived
   * conversation). Never mutates Redis if the conversation is not pinned; never falsely reports success
   * if GET or POST `/api/user/conversation-pins` fails.
   */
  const unpinIfNeededOnLegacyServer = useCallback(
    async (sid, entry) => {
      const headers = { ...(getAuthHeadersRef.current?.() || {}) };
      const { signal: getSignal, cleanup: getCleanup } = makeComposedSignal(undefined, 12000);
      let pinState = null;
      try {
        const res = await fetch(`${API_BASE}/user/conversation-pins`, {
          method: 'GET',
          headers,
          signal: getSignal,
        });
        if (res.status === 404 || res.status === 405 || res.status === 501) {
          return { unpinned: false };
        }
        if (!res.ok) {
          throw createArchiveHttpError(res.status, `读取置顶状态失败（${res.status}）`);
        }
        pinState = await res.json();
      } catch (err) {
        if (syncEntryRef.current !== entry) {
          const disp = new Error('归档会话已切换');
          disp.disposed = true;
          throw disp;
        }
        const failErr = new Error(
          '对话已归档，但核验/取消置顶失败，请稍后重试或在其他设备手动取消置顶。',
        );
        failErr.archiveUnpinFailed = true;
        failErr.archivedCommitted = true;
        failErr.unpinned = false;
        failErr.cause = err;
        setErrorState({ accountKey, message: failErr.message, sticky: true });
        throw failErr;
      } finally {
        getCleanup();
      }

      const ids = Array.isArray(pinState?.conversation_ids) ? pinState.conversation_ids : [];
      const collapsedIds = Array.isArray(pinState?.collapsed_ids) ? pinState.collapsed_ids : [];
      if (!ids.includes(sid) && !collapsedIds.includes(sid)) {
        return { unpinned: false };
      }

      const { signal: postSignal, cleanup: postCleanup } = makeComposedSignal(undefined, 12000);
      try {
        const postRes = await fetch(`${API_BASE}/user/conversation-pins`, {
          method: 'POST',
          headers: { ...headers, 'Content-Type': 'application/json' },
          signal: postSignal,
          body: JSON.stringify({ operations: [{ op: 'remove', id: sid }] }),
        });
        if (!postRes.ok) {
          throw createArchiveHttpError(postRes.status, `取消置顶失败（${postRes.status}）`);
        }
        const nextPins = await postRes.json();
        return { unpinned: true, pins: nextPins };
      } catch (err) {
        if (syncEntryRef.current !== entry) {
          const disp = new Error('归档会话已切换');
          disp.disposed = true;
          throw disp;
        }
        const failErr = new Error(
          '对话已归档，但取消置顶失败，请稍后重试或在其他设备手动取消置顶。',
        );
        failErr.archiveUnpinFailed = true;
        failErr.archivedCommitted = true;
        failErr.unpinned = false;
        failErr.cause = err;
        setErrorState({ accountKey, message: failErr.message, sticky: true });
        throw failErr;
      } finally {
        postCleanup();
      }
    },
    [accountKey],
  );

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
          const res = await entry.sync.setArchived(sid, true);
          // Modern backend atomically unpins in Redis during PUT /api/user/conversation-archives/{id}
          // and returns `unpinned` + `pins`. Only fall back when talking to an older backend (or
          // preSync short-circuit) that did not report `unpinned`.
          if (res && typeof res.unpinned !== 'boolean' && syncEntryRef.current === entry) {
            await unpinIfNeededOnLegacyServer(sid, entry);
          }
          return res;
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
    [accountKey, unpinIfNeededOnLegacyServer],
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

  const checkUnknownArchiveOp = useCallback(
    async (id) => {
      const entry = syncEntryRef.current;
      if (!entry || entry.accountKey !== accountKey) return null;
      return entry.sync.checkUnknownOp(id).catch(() => null);
    },
    [accountKey],
  );

  const dismissUnknownArchiveOp = useCallback(
    (id) => {
      const entry = syncEntryRef.current;
      let res = null;
      if (entry && entry.accountKey === accountKey) {
        res = entry.sync.dismissUnknownOp(id);
      }
      if (res?.dismissed && res.warning) {
        setErrorState({ accountKey, message: res.warning, sticky: true });
      } else {
        setErrorState((prev) => (prev && prev.accountKey === accountKey ? null : prev));
      }
      return res;
    },
    [accountKey],
  );

  const clearDeletedConversationArchive = useCallback(
    (id) => {
      const sid = String(id ?? '').trim();
      if (!sid || !accountKey) return;
      const entry = syncEntryRef.current;
      if (entry && entry.accountKey === accountKey) {
        entry.sync.clearConversation(sid);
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
    busyArchiveIds,
    unconfirmedArchiveIds,
    serverArchivedIds: activeServerSnapshot ? activeServerSnapshot.archivedIds : EMPTY_SET,
    archiveSupported,
    archiveUnsupported,
    casCapability: activeServerSnapshot?.casCapability || 'unknown',
    casGateMode: activeServerSnapshot?.casGateMode || null,
    casSupported: Boolean(activeServerSnapshot?.casSupported),
    legacyDegraded: Boolean(activeServerSnapshot?.legacyDegraded),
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
    checkUnknownArchiveOp,
    dismissUnknownArchiveOp,
    clearDeletedConversationArchive,
  };
}

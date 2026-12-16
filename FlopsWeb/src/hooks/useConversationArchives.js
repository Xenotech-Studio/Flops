import { useCallback, useEffect, useRef, useState } from 'react';
import {
  createArchiveHttpError,
  createConversationArchiveSync,
} from '../utils/conversationArchiveSync.js';

const API_BASE = '/api';
const EMPTY_IDS = [];
const EMPTY_SET = new Set();

function makeRequestSignal() {
  if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
    return AbortSignal.timeout(12000);
  }
  return undefined;
}

/**
 * Account-scoped conversation archive state for FlopsWeb.
 *
 * Syncs with:
 * - GET /api/user/conversation-archives
 * - PUT /api/user/conversation-archives/{conversation_id} { archived: boolean }
 * - SSE /api/conversations/inbox/stream (`type === 'conversation_archives'`)
 *
 * Legacy browser-local `flops_conversation_archived_ids` is intentionally NOT
 * auto-migrated and NOT deleted: without account scoping, timestamps, or a
 * server-side compare-and-set initialize endpoint, auto-uploading local IDs
 * could re-archive conversations already restored on other devices.
 */
export function useConversationArchives({ authenticated, userId, getAuthHeaders }) {
  const [snapshot, setSnapshot] = useState(null);
  const [errorState, setErrorState] = useState(null);

  const syncRef = useRef(null);
  const getAuthHeadersRef = useRef(getAuthHeaders);

  useEffect(() => {
    getAuthHeadersRef.current = getAuthHeaders;
  }, [getAuthHeaders]);

  const accountKey = authenticated && userId ? String(userId) : '';

  useEffect(() => {
    if (!authenticated || !accountKey) {
      syncRef.current = null;
      return undefined;
    }

    let cancelled = false;
    const sync = createConversationArchiveSync({
      request: async (change) => {
        const headers = { ...(getAuthHeadersRef.current?.() || {}) };
        if (change) headers['Content-Type'] = 'application/json';
        const suffix = change ? `/${encodeURIComponent(change.id)}` : '';
        const res = await fetch(`${API_BASE}/user/conversation-archives${suffix}`, {
          method: change ? 'PUT' : 'GET',
          headers,
          signal: makeRequestSignal(),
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
      },
      onChange: (next) => {
        if (cancelled) return;
        setSnapshot({
          accountKey,
          archiveIds: next.archiveIds,
          archivedIds: next.archivedIds,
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

    syncRef.current = sync;
    void sync.start();

    const refreshSilent = () => {
      if (cancelled || syncRef.current !== sync) return;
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
      if (syncRef.current === sync) syncRef.current = null;
    };
  }, [authenticated, accountKey]);

  const setConversationArchived = useCallback(async (id, archived) => {
    const sync = syncRef.current;
    if (!sync) return null;
    setErrorState(null);
    return sync.setArchived(id, archived);
  }, []);

  const refreshArchives = useCallback(async () => {
    const sync = syncRef.current;
    if (!sync) return null;
    return sync.refresh({ silentOnError: true }).catch(() => null);
  }, []);

  const applyArchiveFrame = useCallback((frame, firstOnConnection = false) => {
    syncRef.current?.receive(frame, { authoritative: Boolean(firstOnConnection) });
  }, []);

  const clearArchiveError = useCallback(() => setErrorState(null), []);

  const activeSnapshot = snapshot && snapshot.accountKey === accountKey ? snapshot : null;
  const archiveError = errorState && errorState.accountKey === accountKey ? errorState.message : '';

  return {
    archiveIds: activeSnapshot ? activeSnapshot.archiveIds : EMPTY_IDS,
    archivedIds: activeSnapshot ? activeSnapshot.archivedIds : EMPTY_SET,
    archiveSupported: Boolean(activeSnapshot?.supported),
    archiveUnsupported: Boolean(activeSnapshot?.unsupported),
    archiveError,
    clearArchiveError,
    setConversationArchived,
    refreshArchives,
    applyArchiveFrame,
  };
}

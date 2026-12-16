/**
 * Non-destructive per-account overlay & conflict-resolution model over legacy Web
 * `flops_conversation_archived_ids`.
 *
 * Design invariants & explicit trade-off:
 * - `flops_conversation_archived_ids` is READ-ONLY: never overwritten and never deleted.
 * - Legacy IDs ONLY take effect when:
 *   1. An authenticated account identity (`accountScopeKey`) is known, AND
 *   2. Ownership of the conversation ID is verified in the current account's conversation list
 *      (`ownedConversationIds`), AND
 *   3. The ID has not been dismissed/restored for this account (`dismissedIds`).
 * - Per-account `observedServerIds` is persisted alongside `dismissedIds` and `localArchivedIds`
 *   under `flops_conversation_legacy_archive_state_v1:<scope>`:
 *   - On cold start (first authoritative server snapshot) and every subsequent server snapshot,
 *     any ID previously observed in `observedServerIds` that is now absent from `nextServerIds`
 *     is definitively known to have been restored/deleted on another device and is immediately
 *     added to `dismissedIds` (never resurrected on cold start).
 * - Unobserved legacy IDs (present in `flops_conversation_archived_ids`, verified owned, never
 *   observed in `observedServerIds`, absent from current server snapshot):
 *   - Because legacy localStorage has no timestamps and the server snapshot has no per-ID
 *     restore tombstones, these records are fundamentally undecidable automatically.
 *   - While initial GET is in flight or on old servers (`archiveUnsupported`), they stay hidden
 *     from the active list so upgrades never silently dump old archived chats into active.
 *   - Once new server support is confirmed (`archiveSupported === true`), they are NOT silently
 *     auto-PUT to the server (would overwrite another device's restore) and NOT pretended to be
 *     account-synced: they are partitioned into `legacyPendingIds` for an explicit browser-local
 *     "本机旧归档（未同步）" section where the user chooses per-item or in batch to either
 *     sync-archive to the account or restore to the active list.
 */

export const LEGACY_ARCHIVE_STORAGE_KEY = 'flops_conversation_archived_ids';
export const ACCOUNT_LEGACY_OVERLAY_PREFIX = 'flops_conversation_legacy_archive_state_v1:';

function defaultStorage() {
  try {
    return typeof window !== 'undefined' ? window.localStorage : null;
  } catch {
    return null;
  }
}

function toTrimmedStringSet(values) {
  const out = new Set();
  if (!values) return out;
  for (const v of values) {
    const s = String(v ?? '').trim();
    if (s) out.add(s);
  }
  return out;
}

export function readLegacyRawArchivedIds(storage = defaultStorage()) {
  const out = new Set();
  if (!storage || typeof storage.getItem !== 'function') return out;
  try {
    const raw = storage.getItem(LEGACY_ARCHIVE_STORAGE_KEY);
    if (!raw) return out;
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return out;
    for (let i = 0; i < parsed.length; i += 1) {
      const id = String(parsed[i] ?? '').trim();
      if (id) out.add(id);
    }
  } catch {
    /* ignore malformed storage */
  }
  return out;
}

export function createEmptyAccountOverlay() {
  return {
    dismissedIds: new Set(),
    localArchivedIds: new Set(),
    observedServerIds: new Set(),
  };
}

export function readAccountLegacyOverlay(accountScopeKey, storage = defaultStorage()) {
  const key = String(accountScopeKey || '').trim();
  if (!key || !storage || typeof storage.getItem !== 'function') {
    return createEmptyAccountOverlay();
  }
  try {
    const raw = storage.getItem(`${ACCOUNT_LEGACY_OVERLAY_PREFIX}${key}`);
    if (!raw) return createEmptyAccountOverlay();
    const parsed = JSON.parse(raw);
    return {
      dismissedIds: toTrimmedStringSet(Array.isArray(parsed?.dismissedIds) ? parsed.dismissedIds : []),
      localArchivedIds: toTrimmedStringSet(Array.isArray(parsed?.localArchivedIds) ? parsed.localArchivedIds : []),
      observedServerIds: toTrimmedStringSet(Array.isArray(parsed?.observedServerIds) ? parsed.observedServerIds : []),
    };
  } catch {
    return createEmptyAccountOverlay();
  }
}

export function writeAccountLegacyOverlay(accountScopeKey, overlay, storage = defaultStorage()) {
  const key = String(accountScopeKey || '').trim();
  if (!key || !storage || typeof storage.setItem !== 'function') return;
  try {
    storage.setItem(
      `${ACCOUNT_LEGACY_OVERLAY_PREFIX}${key}`,
      JSON.stringify({
        dismissedIds: [...(overlay?.dismissedIds || [])],
        localArchivedIds: [...(overlay?.localArchivedIds || [])],
        observedServerIds: [...(overlay?.observedServerIds || [])],
      }),
    );
  } catch {
    /* ignore quota / private mode */
  }
}

/**
 * Partitions archive IDs into:
 * - `syncedArchivedIds`: account-synced server archive IDs (or local effective IDs while loading / on old server).
 * - `legacyPendingIds`: verified-owned legacy localStorage IDs that were never observed on the server
 *   once `archiveSupported === true` — shown in the explicit "本机旧归档（未同步）" conflict section.
 * - `effectiveArchivedIds`: union of both (keeps all archived & unresolved legacy chats out of the active list).
 */
export function computeArchivePartitions({
  accountScopeKey,
  serverArchivedIds,
  archiveSupported = false,
  ownedConversationIds,
  legacyRawIds,
  overlay,
}) {
  const scope = String(accountScopeKey || '').trim();
  if (!scope) {
    return {
      effectiveArchivedIds: new Set(),
      syncedArchivedIds: new Set(),
      legacyPendingIds: new Set(),
    };
  }

  const serverSet = toTrimmedStringSet(serverArchivedIds);
  const dismissed = overlay?.dismissedIds || new Set();
  const hasOwned = Boolean(ownedConversationIds && ownedConversationIds.size > 0);

  const localCandidates = new Set();
  if (hasOwned) {
    if (legacyRawIds) {
      for (const id of legacyRawIds) {
        const sid = String(id ?? '').trim();
        if (sid && ownedConversationIds.has(sid) && !dismissed.has(sid) && !serverSet.has(sid)) {
          localCandidates.add(sid);
        }
      }
    }
    if (overlay?.localArchivedIds) {
      for (const id of overlay.localArchivedIds) {
        const sid = String(id ?? '').trim();
        if (sid && ownedConversationIds.has(sid) && !dismissed.has(sid) && !serverSet.has(sid)) {
          localCandidates.add(sid);
        }
      }
    }
  }

  if (archiveSupported) {
    // New server confirmed: keep server-synced and unresolved browser-local legacy archives distinct!
    // Unobserved legacy items remain out of the active list (`effectiveArchivedIds`) AND surface
    // explicitly in `legacyPendingIds` for user decision.
    const effectiveArchivedIds = new Set(serverSet);
    for (const sid of localCandidates) effectiveArchivedIds.add(sid);
    return {
      effectiveArchivedIds,
      syncedArchivedIds: serverSet,
      legacyPendingIds: localCandidates,
    };
  }

  // First paint / slow GET / old server (404/405/501): preserve verified browser legacy archive UX
  // without dumping legacy chats into active or flashing a premature conflict banner.
  const effectiveArchivedIds = new Set(serverSet);
  for (const sid of localCandidates) effectiveArchivedIds.add(sid);
  return {
    effectiveArchivedIds,
    syncedArchivedIds: effectiveArchivedIds,
    legacyPendingIds: new Set(),
  };
}

export function computeEffectiveArchivedIds(params) {
  return computeArchivePartitions(params).effectiveArchivedIds;
}

export function recordAccountLegacyRestore(accountScopeKey, convId, overlay, storage = defaultStorage()) {
  const scope = String(accountScopeKey || '').trim();
  const sid = String(convId ?? '').trim();
  if (!scope || !sid) return overlay || createEmptyAccountOverlay();
  const dismissedIds = new Set(overlay?.dismissedIds || []);
  const localArchivedIds = new Set(overlay?.localArchivedIds || []);
  const observedServerIds = new Set(overlay?.observedServerIds || []);
  const changed = !dismissedIds.has(sid) || localArchivedIds.has(sid) || observedServerIds.has(sid);
  dismissedIds.add(sid);
  localArchivedIds.delete(sid);
  observedServerIds.delete(sid);
  const next = { dismissedIds, localArchivedIds, observedServerIds };
  if (changed) writeAccountLegacyOverlay(scope, next, storage);
  return next;
}

export function recordAccountLegacyLocalArchive(accountScopeKey, convId, overlay, storage = defaultStorage()) {
  const scope = String(accountScopeKey || '').trim();
  const sid = String(convId ?? '').trim();
  if (!scope || !sid) return overlay || createEmptyAccountOverlay();
  const dismissedIds = new Set(overlay?.dismissedIds || []);
  const localArchivedIds = new Set(overlay?.localArchivedIds || []);
  const observedServerIds = new Set(overlay?.observedServerIds || []);
  const changed = dismissedIds.has(sid) || !localArchivedIds.has(sid);
  dismissedIds.delete(sid);
  localArchivedIds.add(sid);
  const next = { dismissedIds, localArchivedIds, observedServerIds };
  if (changed) writeAccountLegacyOverlay(scope, next, storage);
  return next;
}

/**
 * Cold-start & live reconciliation against persisted per-account `observedServerIds`:
 * - Any ID previously observed on the server (including from an earlier browser session before
 *   reload/cold start) that is now absent from `nextServerIds` was restored or deleted elsewhere:
 *   suppress any legacy/local entry via `dismissedIds` so cold start NEVER resurrects it.
 * - Any ID present in `nextServerIds` is recorded into `observedServerIds` (and cleaned from
 *   `localArchivedIds` if previously archived locally on an old server).
 */
export function reconcileServerSnapshotIntoOverlay({
  accountScopeKey,
  nextServerIds,
  legacyRawIds,
  overlay,
  storage = defaultStorage(),
}) {
  const scope = String(accountScopeKey || '').trim();
  if (!scope) return overlay || createEmptyAccountOverlay();

  const current = overlay || createEmptyAccountOverlay();
  const nextServerSet = toTrimmedStringSet(nextServerIds);
  const dismissedIds = new Set(current.dismissedIds || []);
  const localArchivedIds = new Set(current.localArchivedIds || []);
  const observedServerIds = new Set(current.observedServerIds || []);
  let changed = false;

  // 1. Reconcile removals of previously observed server members (works on cold-start first frame!).
  for (const id of [...observedServerIds]) {
    if (nextServerSet.has(id)) continue;
    observedServerIds.delete(id);
    changed = true;
    const inLegacy = Boolean(legacyRawIds?.has(id) || localArchivedIds.has(id));
    if (inLegacy) {
      if (!dismissedIds.has(id)) {
        dismissedIds.add(id);
      }
      localArchivedIds.delete(id);
    }
  }

  // 2. Record all current server members into persisted `observedServerIds`.
  for (const id of nextServerSet) {
    if (!observedServerIds.has(id)) {
      observedServerIds.add(id);
      changed = true;
    }
    if (localArchivedIds.delete(id)) {
      changed = true;
    }
  }

  if (!changed) return current;
  const next = { dismissedIds, localArchivedIds, observedServerIds };
  writeAccountLegacyOverlay(scope, next, storage);
  return next;
}

/** Backward-compatible alias for tests calling the previous name. */
export function reconcileServerRemovalsIntoOverlay({
  accountScopeKey,
  previousServerIds,
  nextServerIds,
  legacyRawIds,
  overlay,
  storage = defaultStorage(),
}) {
  const seeded = overlay || createEmptyAccountOverlay();
  const mergedObserved = new Set(seeded.observedServerIds || []);
  if (previousServerIds) {
    for (const id of previousServerIds) {
      const sid = String(id ?? '').trim();
      if (sid) mergedObserved.add(sid);
    }
  }
  return reconcileServerSnapshotIntoOverlay({
    accountScopeKey,
    nextServerIds,
    legacyRawIds,
    overlay: {
      dismissedIds: new Set(seeded.dismissedIds || []),
      localArchivedIds: new Set(seeded.localArchivedIds || []),
      observedServerIds: mergedObserved,
    },
    storage,
  });
}

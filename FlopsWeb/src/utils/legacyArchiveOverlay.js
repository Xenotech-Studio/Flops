/**
 * Non-destructive per-account overlay over legacy Web `flops_conversation_archived_ids`.
 *
 * Design invariants:
 * - `flops_conversation_archived_ids` is READ-ONLY: never overwritten and never deleted.
 * - Legacy IDs ONLY take effect when:
 *   1. An authenticated account identity (`accountScopeKey`) is known, AND
 *   2. Ownership of the conversation ID is verified in the current account's conversation list
 *      (`ownedConversationIds`), AND
 *   3. The ID has not been dismissed/restored for this account (`dismissedIds`).
 * - Legacy IDs are NEVER automatically uploaded (PUT) to the server, preventing re-archiving
 *   records restored on other devices.
 * - Restores persist per-account under `flops_conversation_legacy_archive_state_v1:<scope>`.
 * - On old servers (`archiveUnsupported`), explicit local archives also persist per-account in
 *   `localArchivedIds` without mutating the original legacy key.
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
  return { dismissedIds: new Set(), localArchivedIds: new Set() };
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
    const dismissedIds = new Set(
      Array.isArray(parsed?.dismissedIds)
        ? parsed.dismissedIds.map((v) => String(v ?? '').trim()).filter(Boolean)
        : [],
    );
    const localArchivedIds = new Set(
      Array.isArray(parsed?.localArchivedIds)
        ? parsed.localArchivedIds.map((v) => String(v ?? '').trim()).filter(Boolean)
        : [],
    );
    return { dismissedIds, localArchivedIds };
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
      }),
    );
  } catch {
    /* ignore quota / private mode */
  }
}

export function computeEffectiveArchivedIds({
  accountScopeKey,
  serverArchivedIds,
  ownedConversationIds,
  legacyRawIds,
  overlay,
}) {
  const scope = String(accountScopeKey || '').trim();
  if (!scope) return new Set();
  const effective = new Set();
  if (serverArchivedIds) {
    for (const id of serverArchivedIds) {
      const sid = String(id ?? '').trim();
      if (sid) effective.add(sid);
    }
  }
  if (!ownedConversationIds || ownedConversationIds.size === 0) {
    return effective;
  }
  const dismissed = overlay?.dismissedIds || new Set();
  if (legacyRawIds) {
    for (const id of legacyRawIds) {
      const sid = String(id ?? '').trim();
      if (sid && ownedConversationIds.has(sid) && !dismissed.has(sid)) {
        effective.add(sid);
      }
    }
  }
  if (overlay?.localArchivedIds) {
    for (const id of overlay.localArchivedIds) {
      const sid = String(id ?? '').trim();
      if (sid && ownedConversationIds.has(sid) && !dismissed.has(sid)) {
        effective.add(sid);
      }
    }
  }
  return effective;
}

export function recordAccountLegacyRestore(accountScopeKey, convId, overlay, storage = defaultStorage()) {
  const scope = String(accountScopeKey || '').trim();
  const sid = String(convId ?? '').trim();
  if (!scope || !sid) return overlay || createEmptyAccountOverlay();
  const dismissedIds = new Set(overlay?.dismissedIds || []);
  const localArchivedIds = new Set(overlay?.localArchivedIds || []);
  const changed = !dismissedIds.has(sid) || localArchivedIds.has(sid);
  dismissedIds.add(sid);
  localArchivedIds.delete(sid);
  const next = { dismissedIds, localArchivedIds };
  if (changed) writeAccountLegacyOverlay(scope, next, storage);
  return next;
}

export function recordAccountLegacyLocalArchive(accountScopeKey, convId, overlay, storage = defaultStorage()) {
  const scope = String(accountScopeKey || '').trim();
  const sid = String(convId ?? '').trim();
  if (!scope || !sid) return overlay || createEmptyAccountOverlay();
  const dismissedIds = new Set(overlay?.dismissedIds || []);
  const localArchivedIds = new Set(overlay?.localArchivedIds || []);
  const changed = dismissedIds.has(sid) || !localArchivedIds.has(sid);
  dismissedIds.delete(sid);
  localArchivedIds.add(sid);
  const next = { dismissedIds, localArchivedIds };
  if (changed) writeAccountLegacyOverlay(scope, next, storage);
  return next;
}

/**
 * If a conversation was previously observed in server archives and is later removed by
 * another device (restore or delete), suppress any matching legacy localStorage entry for
 * this account so the browser never resurrects a cross-device restored conversation.
 */
export function reconcileServerRemovalsIntoOverlay({
  accountScopeKey,
  previousServerIds,
  nextServerIds,
  legacyRawIds,
  overlay,
  storage = defaultStorage(),
}) {
  const scope = String(accountScopeKey || '').trim();
  if (!scope || !previousServerIds || previousServerIds.size === 0) {
    return overlay || createEmptyAccountOverlay();
  }
  const dismissedIds = new Set(overlay?.dismissedIds || []);
  const localArchivedIds = new Set(overlay?.localArchivedIds || []);
  let changed = false;
  for (const id of previousServerIds) {
    if (nextServerIds && nextServerIds.has(id)) continue;
    const inLegacy = Boolean(legacyRawIds?.has(id) || localArchivedIds.has(id));
    if (inLegacy) {
      if (!dismissedIds.has(id)) {
        dismissedIds.add(id);
        changed = true;
      }
      if (localArchivedIds.delete(id)) {
        changed = true;
      }
    }
  }
  if (!changed) return overlay || createEmptyAccountOverlay();
  const next = { dismissedIds, localArchivedIds };
  writeAccountLegacyOverlay(scope, next, storage);
  return next;
}

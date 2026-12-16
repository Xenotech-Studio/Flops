/**
 * Account-scoped conversation archive sync engine (FlopsWeb).
 *
 * Unified safety & persistence lifecycle invariant:
 * - Unarchive (`archived: false`) NEVER exposes a previously hidden conversation into the active
 *   list until the server explicitly confirms the operation, returns a definitive authoritative
 *   conflict, or the conversation is deleted.
 * - Write-ahead persistence BEFORE remote write: before sending a remote unarchive `PUT` for a
 *   hidden conversation on a scoped session, a per-item guard record is durably persisted and
 *   read-back verified. If persistence fails (quota/private mode/disabled storage), the remote
 *   `PUT` is aborted with `err.persistenceFailed = true` instead of pretending protection exists.
 * - Once `PUT` returns `putFrame` (before confirm `GET`), the per-item guard is upgraded with
 *   `{ phase: 'confirming', epoch, seq }` so disposal/crash while confirm `GET` is in flight
 *   still restores exact protection on rebuild.
 * - Concurrent multi-instance / multi-tab safe storage: EVERY `(accountScopeKey, convId)` uses
 *   its own independent key (`flops_archive_guard_v2:<encScope>:<encId>` and
 *   `flops_archive_tombstone_v2:<encScope>:<encId>`). Zero whole-table read-modify-write merges,
 *   so Tab A writing conv A and Tab B writing conv B can never overwrite each other.
 * - Delete tombstone + generation fencing: deleting a conversation writes a monotonic per-item
 *   tombstone (`gen`) and removes the guard. Any late in-flight `PUT` / confirm `GET` (same
 *   instance OR another instance) compares its captured `baseTombstoneGen` against live storage
 *   before/after every write and can NEVER recreate a deleted guard.
 * - Minimal metadata only: stores only conversation ID (already a plaintext route field) and
 *   sync version/flags — NEVER titles, messages, or credentials.
 */

const UNSUPPORTED_STATUSES = new Set([404, 405, 501]);
const DEFAULT_CONFIRM_RETRY_DELAYS_MS = [250, 750, 1500];
const MAX_RECONFIRM_ATTEMPTS = 3;

export const UNCONFIRMED_ARCHIVE_GUARD_KEY_PREFIX = 'flops_archive_guard_v2:';
export const UNCONFIRMED_ARCHIVE_TOMBSTONE_KEY_PREFIX = 'flops_archive_tombstone_v2:';
// Backward-compatible alias for tests/diagnostics referencing the guard prefix.
export const UNCONFIRMED_ARCHIVE_STORAGE_PREFIX = UNCONFIRMED_ARCHIVE_GUARD_KEY_PREFIX;

let nextLocalOpSeq = 0;

function makeOpId() {
  nextLocalOpSeq += 1;
  const rand = Math.random().toString(36).slice(2, 10);
  return `op_${Date.now()}_${nextLocalOpSeq}_${rand}`;
}

function defaultStorage() {
  try {
    return typeof window !== 'undefined' ? window.localStorage : null;
  } catch {
    return null;
  }
}

function defaultStorageEvents() {
  try {
    return typeof window !== 'undefined' && typeof window.addEventListener === 'function'
      ? window
      : null;
  } catch {
    return null;
  }
}

export function buildArchiveGuardScopePrefix(accountScopeKey) {
  const scope = String(accountScopeKey || '').trim();
  if (!scope) return '';
  return `${UNCONFIRMED_ARCHIVE_GUARD_KEY_PREFIX}${encodeURIComponent(scope)}:`;
}

export function buildArchiveTombstoneScopePrefix(accountScopeKey) {
  const scope = String(accountScopeKey || '').trim();
  if (!scope) return '';
  return `${UNCONFIRMED_ARCHIVE_TOMBSTONE_KEY_PREFIX}${encodeURIComponent(scope)}:`;
}

export function buildArchiveGuardItemKey(accountScopeKey, id) {
  const prefix = buildArchiveGuardScopePrefix(accountScopeKey);
  const sid = String(id ?? '').trim();
  if (!prefix || !sid) return '';
  return `${prefix}${encodeURIComponent(sid)}`;
}

export function buildArchiveTombstoneItemKey(accountScopeKey, id) {
  const prefix = buildArchiveTombstoneScopePrefix(accountScopeKey);
  const sid = String(id ?? '').trim();
  if (!prefix || !sid) return '';
  return `${prefix}${encodeURIComponent(sid)}`;
}

function listStorageKeysWithPrefix(storage, prefix) {
  if (!storage || !prefix) return [];
  const keys = [];
  try {
    if (typeof storage.length === 'number' && typeof storage.key === 'function') {
      for (let i = 0; i < storage.length; i += 1) {
        const k = storage.key(i);
        if (typeof k === 'string' && k.startsWith(prefix)) {
          keys.push(k);
        }
      }
      return keys;
    }
    if (storage.map instanceof Map) {
      for (const k of storage.map.keys()) {
        if (typeof k === 'string' && k.startsWith(prefix)) keys.push(k);
      }
      return keys;
    }
    if (typeof storage.keys === 'function') {
      for (const k of storage.keys()) {
        if (typeof k === 'string' && k.startsWith(prefix)) keys.push(k);
      }
      return keys;
    }
    for (const k of Object.keys(storage)) {
      if (k.startsWith(prefix)) keys.push(k);
    }
  } catch {
    return [];
  }
  return keys;
}

function parseTombstoneRaw(raw, expectedId) {
  if (!raw || typeof raw !== 'string') return 0;
  try {
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return 0;
    if (parsed.v !== 2 || parsed.deleted !== true) return 0;
    if (String(parsed.id ?? '').trim() !== expectedId) return 0;
    if (!Number.isInteger(parsed.gen) || parsed.gen <= 0) return 0;
    return parsed.gen;
  } catch {
    return 0;
  }
}

export function readDeleteTombstoneGen(accountScopeKey, id, storage = defaultStorage()) {
  const sid = String(id ?? '').trim();
  const key = buildArchiveTombstoneItemKey(accountScopeKey, sid);
  if (!key || !storage || typeof storage.getItem !== 'function') return 0;
  try {
    return parseTombstoneRaw(storage.getItem(key), sid);
  } catch {
    return 0;
  }
}

export function writeDeleteTombstone(accountScopeKey, id, storage = defaultStorage()) {
  const scope = String(accountScopeKey || '').trim();
  const sid = String(id ?? '').trim();
  if (!scope || !sid) return { ok: false, gen: 0, error: new Error('无效的删除标记参数') };
  const guardKey = buildArchiveGuardItemKey(scope, sid);
  const tombKey = buildArchiveTombstoneItemKey(scope, sid);
  // Remove guard first (frees storage space before writing tombstone).
  if (storage && typeof storage.removeItem === 'function') {
    try {
      storage.removeItem(guardKey);
    } catch {
      /* ignore remove failure, still attempt tombstone */
    }
  }
  if (!storage || typeof storage.setItem !== 'function' || typeof storage.getItem !== 'function') {
    const err = new Error('本地存储不可用，无法写入删除标记');
    err.persistenceFailed = true;
    return { ok: false, gen: 0, error: err };
  }
  const prevGen = readDeleteTombstoneGen(scope, sid, storage);
  const nextGen = prevGen + 1;
  const payload = JSON.stringify({
    v: 2,
    id: sid,
    deleted: true,
    gen: nextGen,
  });
  try {
    storage.setItem(tombKey, payload);
    const verifiedGen = readDeleteTombstoneGen(scope, sid, storage);
    if (verifiedGen < nextGen) {
      const err = new Error('本地存储写入校验失败，无法持久化删除标记');
      err.persistenceFailed = true;
      return { ok: false, gen: verifiedGen, error: err };
    }
    return { ok: true, gen: verifiedGen, error: null };
  } catch (cause) {
    const err = new Error('本地存储写入失败，无法持久化删除标记');
    err.persistenceFailed = true;
    err.cause = cause;
    return { ok: false, gen: prevGen, error: err };
  }
}

function parseGuardRaw(raw, expectedId = null) {
  if (!raw || typeof raw !== 'string') return null;
  try {
    const item = JSON.parse(raw);
    if (!item || typeof item !== 'object' || item.v !== 2) return null;
    const id = String(item.id ?? '').trim();
    if (!id || (expectedId !== null && id !== expectedId)) return null;
    if (typeof item.archived !== 'boolean') return null;
    const phase = item.phase;
    if (phase !== 'in_flight' && phase !== 'confirming' && phase !== 'unconfirmed') return null;
    const opId = typeof item.opId === 'string' && item.opId.trim().length > 0 ? item.opId.trim() : '';
    if (!opId) return null;
    const baseTombstoneGen =
      Number.isInteger(item.baseTombstoneGen) && item.baseTombstoneGen >= 0
        ? item.baseTombstoneGen
        : 0;

    let putFrame = null;
    if (phase !== 'in_flight') {
      if (!Number.isInteger(item.seq) || item.seq < 0) return null;
      if (item.epoch !== undefined && (typeof item.epoch !== 'string' || item.epoch.trim().length === 0)) {
        return null;
      }
      putFrame = {
        conversation_ids: item.archived ? [id] : [],
        epoch: item.epoch,
        seq: item.seq,
      };
    }

    const baseEpoch =
      typeof item.baseEpoch === 'string' && item.baseEpoch.trim().length > 0
        ? item.baseEpoch.trim()
        : undefined;
    const baseSeq =
      Number.isInteger(item.baseSeq) && item.baseSeq >= 0 ? item.baseSeq : -1;

    return {
      id,
      archived: item.archived,
      phase,
      opId,
      keepHidden: Boolean(item.keepHidden),
      putFrame,
      baseEpoch,
      baseSeq,
      baseTombstoneGen,
    };
  } catch {
    return null;
  }
}

export function readPersistedArchiveGuardItem(accountScopeKey, id, storage = defaultStorage()) {
  const scope = String(accountScopeKey || '').trim();
  const sid = String(id ?? '').trim();
  if (!scope || !sid || !storage || typeof storage.getItem !== 'function') return null;
  const key = buildArchiveGuardItemKey(scope, sid);
  let raw = null;
  try {
    raw = storage.getItem(key);
  } catch {
    return null;
  }
  const guard = parseGuardRaw(raw, sid);
  if (!guard) return null;
  const liveTombstoneGen = readDeleteTombstoneGen(scope, sid, storage);
  if (liveTombstoneGen > guard.baseTombstoneGen) {
    // Dominated by a delete tombstone — ignore and purge orphaned guard best-effort.
    if (typeof storage.removeItem === 'function') {
      try {
        storage.removeItem(key);
      } catch {
        /* ignore */
      }
    }
    return null;
  }
  return guard;
}

export function writePersistedArchiveGuardItem(accountScopeKey, record, storage = defaultStorage()) {
  const scope = String(accountScopeKey || '').trim();
  const sid = String(record?.id ?? '').trim();
  if (!scope || !sid) {
    const err = new Error('无效的归档保护参数');
    err.persistenceFailed = true;
    return { ok: false, deleted: false, persistenceFailed: true, error: err };
  }
  if (!storage || typeof storage.setItem !== 'function' || typeof storage.getItem !== 'function') {
    const err = new Error('本地存储不可用，无法保存待确认保护');
    err.persistenceFailed = true;
    return { ok: false, deleted: false, persistenceFailed: true, error: err };
  }

  const baseTombstoneGen =
    Number.isInteger(record.baseTombstoneGen) && record.baseTombstoneGen >= 0
      ? record.baseTombstoneGen
      : 0;
  // 1. Pre-write tombstone check: if deleted after this operation started, refuse to write!
  const preGen = readDeleteTombstoneGen(scope, sid, storage);
  if (preGen > baseTombstoneGen) {
    const guardKey = buildArchiveGuardItemKey(scope, sid);
    if (typeof storage.removeItem === 'function') {
      try { storage.removeItem(guardKey); } catch { /* ignore */ }
    }
    return { ok: false, deleted: true, tombstoneGen: preGen, persistenceFailed: false, error: null };
  }

  const phase = record.phase || (record.putFrame ? 'unconfirmed' : 'in_flight');
  const opId = String(record.opId || makeOpId()).trim();
  const payloadObj = {
    v: 2,
    id: sid,
    archived: Boolean(record.archived),
    phase,
    opId,
    keepHidden: Boolean(record.keepHidden),
    ...(record.putFrame?.epoch !== undefined ? { epoch: record.putFrame.epoch } : {}),
    ...(record.putFrame && Number.isInteger(record.putFrame.seq) ? { seq: record.putFrame.seq } : {}),
    ...(typeof record.baseEpoch === 'string' && record.baseEpoch.trim() ? { baseEpoch: record.baseEpoch.trim() } : {}),
    ...(Number.isInteger(record.baseSeq) && record.baseSeq >= 0 ? { baseSeq: record.baseSeq } : {}),
    baseTombstoneGen,
  };

  const guardKey = buildArchiveGuardItemKey(scope, sid);
  try {
    storage.setItem(guardKey, JSON.stringify(payloadObj));
    // 2. Read-back verification: ensure storage did not silently drop/truncate the record.
    const verified = parseGuardRaw(storage.getItem(guardKey), sid);
    if (
      !verified ||
      verified.opId !== opId ||
      verified.phase !== phase ||
      verified.keepHidden !== Boolean(record.keepHidden)
    ) {
      const err = new Error('本地存储校验失败，无法确认待确认保护已落盘');
      err.persistenceFailed = true;
      return { ok: false, deleted: false, persistenceFailed: true, error: err };
    }
  } catch (cause) {
    const err = new Error('本地存储空间不足或不可用，无法保存待确认保护');
    err.persistenceFailed = true;
    err.cause = cause;
    return { ok: false, deleted: false, persistenceFailed: true, error: err };
  }

  // 3. Post-write tombstone re-check: closes micro-race with a concurrent tab delete!
  const postGen = readDeleteTombstoneGen(scope, sid, storage);
  if (postGen > baseTombstoneGen) {
    if (typeof storage.removeItem === 'function') {
      try { storage.removeItem(guardKey); } catch { /* ignore */ }
    }
    return { ok: false, deleted: true, tombstoneGen: postGen, persistenceFailed: false, error: null };
  }

  return { ok: true, deleted: false, persistenceFailed: false, error: null };
}

export function readPersistedUnconfirmedArchives(accountScopeKey, storage = defaultStorage()) {
  const scope = String(accountScopeKey || '').trim();
  const prefix = buildArchiveGuardScopePrefix(scope);
  if (!prefix || !storage || typeof storage.getItem !== 'function') return [];
  const keys = listStorageKeysWithPrefix(storage, prefix);
  const out = [];
  const seen = new Set();
  for (let i = 0; i < keys.length; i += 1) {
    const encId = keys[i].slice(prefix.length);
    let sid = '';
    try {
      sid = decodeURIComponent(encId).trim();
    } catch {
      continue;
    }
    if (!sid || seen.has(sid)) continue;
    const guard = readPersistedArchiveGuardItem(scope, sid, storage);
    if (guard) {
      seen.add(sid);
      out.push(guard);
    }
  }
  return out;
}

export function removePersistedUnconfirmedArchive(accountScopeKey, id, storage = defaultStorage()) {
  return writeDeleteTombstone(accountScopeKey, id, storage);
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
  if (!frame || !op) return false;
  if (op.putFrame) {
    if (frame.epoch !== op.putFrame.epoch) return false;
    if (frame.seq < op.putFrame.seq) return false;
    return frame.conversation_ids.includes(op.id) === op.archived;
  }
  // Write-ahead in_flight record (crashed/disposed before PUT response arrived):
  // confirmed only if same baseEpoch progressed strictly past baseSeq with desired membership.
  if (op.phase === 'in_flight' && op.baseEpoch && frame.epoch === op.baseEpoch && frame.seq > op.baseSeq) {
    return frame.conversation_ids.includes(op.id) === op.archived;
  }
  return false;
}

function isDefinitiveAuthoritativeConflict(frame, op) {
  if (!frame || !op) return false;
  if (op.putFrame) {
    if (frame.epoch !== op.putFrame.epoch) return false;
    if (frame.seq < op.putFrame.seq) return false;
    return frame.conversation_ids.includes(op.id) !== op.archived;
  }
  if (op.phase === 'in_flight' && op.baseEpoch && frame.epoch === op.baseEpoch && frame.seq > op.baseSeq) {
    return frame.conversation_ids.includes(op.id) !== op.archived;
  }
  return false;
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

function createPersistenceBlockedError(cause) {
  const err = new Error('本地存储不可用或空间不足，已取消本次取消归档以避免状态不一致，请清理存储空间后重试');
  err.persistenceFailed = true;
  if (cause) err.cause = cause;
  return err;
}

function createConversationDeletedError() {
  const err = new Error('该对话已删除');
  err.conversationDeleted = true;
  return err;
}

function removeGuardItemIfMatching(
  scope,
  sid,
  { opId = null, supersededOpIds = null, resolvedByFrame = null } = {},
  storage,
) {
  if (!scope || !sid || !storage) return { removed: true, keptNewer: null };
  const onDisk = readPersistedArchiveGuardItem(scope, sid, storage);
  if (!onDisk) return { removed: true, keptNewer: null };
  const matchesOp =
    Boolean(opId && onDisk.opId === opId) ||
    Boolean(Array.isArray(supersededOpIds) && supersededOpIds.includes(onDisk.opId));
  const resolvedByServer = Boolean(
    resolvedByFrame &&
      (isFrameConfirmedForOp(resolvedByFrame, onDisk) ||
        isDefinitiveAuthoritativeConflict(resolvedByFrame, onDisk)),
  );
  if (!matchesOp && !resolvedByServer) {
    // Another instance wrote a newer unresolved guard for the same ID — preserve it!
    return { removed: false, keptNewer: onDisk };
  }
  if (typeof storage.removeItem === 'function') {
    try {
      storage.removeItem(buildArchiveGuardItemKey(scope, sid));
    } catch {
      /* ignore remove failure */
    }
  }
  return { removed: true, keptNewer: null };
}

export function createConversationArchiveSync({
  request,
  onChange,
  onError,
  confirmRetryDelaysMs = DEFAULT_CONFIRM_RETRY_DELAYS_MS,
  accountScopeKey = '',
  storage = defaultStorage(),
  storageEvents = defaultStorageEvents(),
}) {
  const scopeKey = String(accountScopeKey || '').trim();
  const guardScopePrefix = buildArchiveGuardScopePrefix(scopeKey);
  const tombstoneScopePrefix = buildArchiveTombstoneScopePrefix(scopeKey);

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
  const localDeletedGenById = new Map();
  const abortController = typeof AbortController !== 'undefined' ? new AbortController() : null;

  const getLocalDeleteGen = (sid) => localDeletedGenById.get(sid) || 0;

  const isOpDeleted = (op) => {
    if (!op) return false;
    if (getLocalDeleteGen(op.id) > op.startLocalDeleteGen) return true;
    if (scopeKey) {
      const liveGen = readDeleteTombstoneGen(scopeKey, op.id, storage);
      if (liveGen > op.startStorageTombstoneGen) return true;
    }
    return false;
  };

  const syncPendingConfirmTrigger = () => {
    if (unconfirmedOps.length === 0) {
      pendingConfirmTrigger = null;
    } else {
      const latest = unconfirmedOps[unconfirmedOps.length - 1];
      pendingConfirmTrigger = {
        epoch: latest.putFrame?.epoch ?? latest.baseEpoch,
        seq: latest.putFrame?.seq ?? (latest.baseSeq >= 0 ? latest.baseSeq : 0),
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
    // Snapshot before any storage mutations so synchronous storage-event re-entrancy cannot skip items.
    const snapshot = unconfirmedOps.slice();
    const toRemove = [];
    const remainingIds = new Set();
    let changed = false;
    for (let i = 0; i < snapshot.length; i += 1) {
      const op = snapshot[i];
      if (scopeKey) {
        const liveTombGen = readDeleteTombstoneGen(scopeKey, op.id, storage);
        if (liveTombGen > (op.baseTombstoneGen || 0)) {
          changed = true;
          continue;
        }
      }
      if (isFrameConfirmedForOp(serverFrame, op) || isDefinitiveAuthoritativeConflict(serverFrame, op)) {
        changed = true;
        toRemove.push(op);
      } else {
        remainingIds.add(op.id);
      }
    }
    if (!changed) return false;
    unconfirmedOps = snapshot.filter((op) => remainingIds.has(op.id));
    syncPendingConfirmTrigger();
    if (scopeKey && toRemove.length > 0) {
      for (let i = 0; i < toRemove.length; i += 1) {
        const op = toRemove[i];
        const rm = removeGuardItemIfMatching(
          scopeKey,
          op.id,
          { opId: op.opId, resolvedByFrame: serverFrame },
          storage,
        );
        if (!rm.removed && rm.keptNewer && !unconfirmedOps.some((x) => x.id === op.id)) {
          unconfirmedOps = [...unconfirmedOps, rm.keptNewer];
          syncPendingConfirmTrigger();
        }
      }
    }
    return true;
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
        return {
          status: applied || (serverFrame && serverFrame.epoch === normalizedRaw.epoch && serverFrame.seq === normalizedRaw.seq)
            ? 'applied'
            : 'discarded',
          frame: applied ? serverFrame : normalizedRaw,
          error: null,
        };
      } catch (error) {
        if (disposed) return { status: 'aborted', frame: null, error };
        if (isArchiveUnsupportedStatus(error?.status)) {
          if (!supported) {
            unsupported = true;
            emit();
          }
          return { status: 'unsupported', frame: null, error };
        }
        if (!silentOnError && error?.name !== 'AbortError') {
          onError?.(error);
        }
        return { status: 'failed', frame: null, error };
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
      if (isOpDeleted(current)) return { outcome: 'deleted', error: createConversationDeletedError() };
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
      if (isOpDeleted(current)) {
        return { outcome: 'deleted', error: createConversationDeletedError() };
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

  const unlockUnconfirmedForId = (
    sid,
    { opId = null, supersededOpIds = null, resolvedByFrame = null, forceRemove = false } = {},
  ) => {
    let keptNewer = null;
    if (scopeKey && !forceRemove) {
      const rm = removeGuardItemIfMatching(
        scopeKey,
        sid,
        { opId, supersededOpIds, resolvedByFrame },
        storage,
      );
      if (!rm.removed && rm.keptNewer) {
        keptNewer = rm.keptNewer;
      }
    }
    const filtered = unconfirmedOps.filter((op) => op.id !== sid);
    unconfirmedOps = keptNewer ? [...filtered, keptNewer] : filtered;
    syncPendingConfirmTrigger();
  };

  const settleDeleted = (current) => {
    current.inFlightKeepHidden = false;
    if (pending[0] === current) pending.shift();
    // Ensure any stale guard for this ID is removed without touching other IDs.
    if (scopeKey && storage && typeof storage.removeItem === 'function') {
      try {
        storage.removeItem(buildArchiveGuardItemKey(scopeKey, current.id));
      } catch {
        /* ignore */
      }
    }
    unconfirmedOps = unconfirmedOps.filter((op) => op.id !== current.id);
    syncPendingConfirmTrigger();
    emit();
    current.reject(createConversationDeletedError());
  };

  const settleConfirmed = (current) => {
    if (isOpDeleted(current)) {
      settleDeleted(current);
      return;
    }
    if (pending[0] === current) pending.shift();
    const supersededOpIds = current.priorGuardOpId
      ? [current.opId, current.priorGuardOpId]
      : [current.opId];
    unlockUnconfirmedForId(current.id, {
      opId: current.opId,
      supersededOpIds,
      resolvedByFrame: serverFrame,
    });
    emit();
    current.resolve(serverFrame);
  };

  const settleConflict = (current, conflictErr) => {
    if (isOpDeleted(current)) {
      settleDeleted(current);
      return;
    }
    if (pending[0] === current) pending.shift();
    const supersededOpIds = current.priorGuardOpId
      ? [current.opId, current.priorGuardOpId]
      : [current.opId];
    unlockUnconfirmedForId(current.id, {
      opId: current.opId,
      supersededOpIds,
      resolvedByFrame: serverFrame,
    });
    emit();
    const err = conflictErr || createAuthoritativeConflictError(current.archived);
    onError?.(err);
    current.reject(err);
  };

  const settleUnknown = (current, unknownErr) => {
    if (isOpDeleted(current)) {
      settleDeleted(current);
      return;
    }
    if (pending[0] === current) pending.shift();
    const priorKeepHidden = hasHiddenUnconfirmedGuard(current.id);
    const keepHidden = Boolean(current.archived || current.inFlightKeepHidden || priorKeepHidden);
    const guardRecord = {
      id: current.id,
      archived: current.archived,
      phase: current.putFrame ? 'unconfirmed' : 'in_flight',
      opId: current.opId,
      putFrame: current.putFrame,
      keepHidden,
      baseEpoch: current.baseEpoch,
      baseSeq: current.baseSeq,
      baseTombstoneGen: current.startStorageTombstoneGen,
    };

    let persistFailed = false;
    let persistCause = null;
    if (scopeKey) {
      const w = writePersistedArchiveGuardItem(scopeKey, guardRecord, storage);
      if (w.deleted) {
        unconfirmedOps = unconfirmedOps.filter((op) => op.id !== current.id);
        syncPendingConfirmTrigger();
        emit();
        current.reject(createConversationDeletedError());
        return;
      }
      if (!w.ok) {
        persistFailed = true;
        persistCause = w.error;
      }
    }

    unconfirmedOps = [
      ...unconfirmedOps.filter((op) => op.id !== current.id),
      guardRecord,
    ];
    syncPendingConfirmTrigger();
    emit();
    const finalErr = persistFailed
      ? new Error('归档状态暂未确认，且本地持久化失败，刷新后可能无法保留待确认保护，请稍后重试或清理存储空间')
      : unknownErr || new Error('归档状态暂未确认，已保留当前状态等待对账，请稍后重试');
    finalErr.confirmationPending = true;
    if (persistFailed) {
      finalErr.persistenceFailed = true;
      if (persistCause) finalErr.cause = persistCause;
    }
    if (finalErr?.name !== 'AbortError') {
      onError?.(finalErr);
    }
    current.reject(finalErr);
  };

  const failPersistenceBeforeWrite = (current, cause) => {
    if (pending[0] === current) pending.shift();
    // Remote PUT was NEVER sent; item remains safely hidden in serverFrame or prior unconfirmedOps.
    emit();
    const err = createPersistenceBlockedError(cause);
    onError?.(err);
    current.reject(err);
  };

  const drain = async () => {
    if (sending || disposed) return;
    sending = true;
    try {
      while (pending.length > 0 && !disposed) {
        const current = pending[0];
        const opRollbackGen = rollbackGen;
        if (isOpDeleted(current)) {
          settleDeleted(current);
          continue;
        }
        // Re-evaluate hidden guard from authoritative serverFrame + existing unconfirmedOps right
        // as this op becomes active (after any prior queued ops have already settled).
        if (!current.archived) {
          current.inFlightKeepHidden = Boolean(
            serverFrame?.conversation_ids.includes(current.id) ||
              hasHiddenUnconfirmedGuard(current.id),
          );
        }
        current.baseEpoch = serverFrame?.epoch;
        current.baseSeq = serverFrame ? serverFrame.seq : -1;

        const existingGuard = unconfirmedOps.find((op) => op.id === current.id) || null;
        current.priorGuardOpId = existingGuard?.opId || null;
        const priorKeepHidden = Boolean(existingGuard?.keepHidden);
        const needsWriteAhead = Boolean(!current.archived && current.inFlightKeepHidden);

        // Mandatory Write-Ahead Persistence Gate BEFORE remote PUT!
        // Never allow a remote unarchive write without durable local protection on disk.
        let wroteOwnWriteAhead = false;
        if (scopeKey && needsWriteAhead) {
          if (priorKeepHidden && existingGuard) {
            // Preserve the existing guard intact without overwriting it — verify it is durable on disk.
            const onDisk = readPersistedArchiveGuardItem(scopeKey, current.id, storage);
            if (!onDisk || !onDisk.keepHidden) {
              const restored = writePersistedArchiveGuardItem(scopeKey, existingGuard, storage);
              if (restored.deleted) {
                settleDeleted(current);
                continue;
              }
              if (!restored.ok) {
                failPersistenceBeforeWrite(current, restored.error);
                continue;
              }
            }
          } else {
            const walRecord = {
              id: current.id,
              archived: false,
              phase: 'in_flight',
              opId: current.opId,
              keepHidden: true,
              putFrame: null,
              baseEpoch: current.baseEpoch,
              baseSeq: current.baseSeq,
              baseTombstoneGen: current.startStorageTombstoneGen,
            };
            const w = writePersistedArchiveGuardItem(scopeKey, walRecord, storage);
            if (w.deleted) {
              settleDeleted(current);
              continue;
            }
            if (!w.ok) {
              failPersistenceBeforeWrite(current, w.error);
              continue;
            }
            wroteOwnWriteAhead = true;
            current.wroteOwnWriteAhead = true;
          }
        }

        try {
          const raw = await request(
            { id: current.id, archived: current.archived },
            { signal: abortController?.signal },
          );
          if (disposed) break;
          if (isOpDeleted(current)) {
            settleDeleted(current);
            continue;
          }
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
            if (isOpDeleted(current)) {
              settleDeleted(current);
              continue;
            }
            if (isFrameConfirmedForOp(serverFrame, current)) {
              settleConfirmed(current);
              continue;
            }
            if (isDefinitiveAuthoritativeConflict(serverFrame, current)) {
              settleConflict(current, createAuthoritativeConflictError(current.archived));
              continue;
            }
          }

          // Upgrade persisted guard with exact putFrame BEFORE confirm GET starts so disposing
          // mid-confirm-GET still restores exact versioned protection on rebuild!
          if (scopeKey) {
            const confirmingGuard = {
              id: current.id,
              archived: current.archived,
              phase: 'confirming',
              opId: current.opId,
              keepHidden: Boolean(
                current.archived || current.inFlightKeepHidden || hasHiddenUnconfirmedGuard(current.id),
              ),
              putFrame,
              baseEpoch: current.baseEpoch,
              baseSeq: current.baseSeq,
              baseTombstoneGen: current.startStorageTombstoneGen,
            };
            const upg = writePersistedArchiveGuardItem(scopeKey, confirmingGuard, storage);
            if (upg.deleted) {
              settleDeleted(current);
              continue;
            }
            if (!upg.ok) {
              current.upgradePersistenceFailed = true;
              current.upgradePersistenceError = upg.error;
            }
          }

          const { outcome, error: confirmErr } = await confirmPutAfterResponse(current);
          if (disposed || outcome === 'aborted') break;
          if (outcome === 'deleted') {
            settleDeleted(current);
          } else if (outcome === 'confirmed') {
            settleConfirmed(current);
          } else if (outcome === 'conflict') {
            settleConflict(current, confirmErr);
          } else {
            settleUnknown(current, confirmErr);
          }
        } catch (error) {
          if (disposed) break;
          if (isOpDeleted(current)) {
            settleDeleted(current);
            continue;
          }
          const status = error?.status;
          const definitiveClientRejection = status === 400 || status === 404 || status === 422;

          if (wroteOwnWriteAhead && scopeKey) {
            if (definitiveClientRejection) {
              // Server definitively rejected before mutating state — remove only our own WAL key.
              removeGuardItemIfMatching(scopeKey, current.id, { opId: current.opId }, storage);
            } else if (error?.name !== 'AbortError') {
              // Ambiguous 5xx / network error: reconcile first; if server still shows archived,
              // clear our WAL; otherwise keep protection active in unconfirmedOps!
              await refreshInternal({ silentOnError: true });
              if (disposed) break;
              if (isOpDeleted(current)) {
                settleDeleted(current);
                continue;
              }
              if (serverFrame && serverFrame.conversation_ids.includes(current.id)) {
                removeGuardItemIfMatching(scopeKey, current.id, { opId: current.opId }, storage);
              } else {
                settleUnknown(current, error);
                continue;
              }
            }
          }

          // Failed PUT (e.g. 422 / 500 / network): NEVER delete pre-existing unconfirmedOps!
          if (pending[0] === current) pending.shift();
          emit();
          if (error?.name !== 'AbortError') {
            onError?.(error);
          }
          current.reject(error);
          if (!wroteOwnWriteAhead && error?.name !== 'AbortError' && !definitiveClientRejection) {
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

  // Cross-tab / multi-instance storage synchronization listener (strictly scoped to this account+server).
  const handleStorageEvent = (ev) => {
    if (disposed || !scopeKey) return;
    const key = ev?.key;
    if (key === null) {
      unconfirmedOps = readPersistedUnconfirmedArchives(scopeKey, storage);
      syncPendingConfirmTrigger();
      emit();
      return;
    }
    if (typeof key !== 'string') return;
    if (key.startsWith(tombstoneScopePrefix)) {
      let sid = '';
      try {
        sid = decodeURIComponent(key.slice(tombstoneScopePrefix.length)).trim();
      } catch {
        return;
      }
      if (!sid) return;
      const liveGen = readDeleteTombstoneGen(scopeKey, sid, storage);
      if (liveGen > 0) {
        localDeletedGenById.set(sid, getLocalDeleteGen(sid) + 1);
        for (let i = 0; i < pending.length; i += 1) {
          if (pending[i].id === sid) {
            pending[i].inFlightKeepHidden = false;
          }
        }
        const before = unconfirmedOps.length;
        unconfirmedOps = unconfirmedOps.filter((op) => op.id !== sid);
        if (unconfirmedOps.length !== before || pending.some((p) => p.id === sid)) {
          syncPendingConfirmTrigger();
          emit();
        }
      }
      return;
    }
    if (key.startsWith(guardScopePrefix)) {
      let sid = '';
      try {
        sid = decodeURIComponent(key.slice(guardScopePrefix.length)).trim();
      } catch {
        return;
      }
      if (!sid) return;
      const onDisk = readPersistedArchiveGuardItem(scopeKey, sid, storage);
      if (onDisk) {
        if (
          serverFrame &&
          (isFrameConfirmedForOp(serverFrame, onDisk) ||
            isDefinitiveAuthoritativeConflict(serverFrame, onDisk))
        ) {
          removeGuardItemIfMatching(
            scopeKey,
            sid,
            { opId: onDisk.opId, resolvedByFrame: serverFrame },
            storage,
          );
          const filtered = unconfirmedOps.filter((op) => op.id !== sid);
          if (filtered.length !== unconfirmedOps.length) {
            unconfirmedOps = filtered;
            syncPendingConfirmTrigger();
            emit();
          }
          return;
        }
        unconfirmedOps = [...unconfirmedOps.filter((op) => op.id !== sid), onDisk];
        syncPendingConfirmTrigger();
        emit();
      } else {
        const before = unconfirmedOps.length;
        unconfirmedOps = unconfirmedOps.filter((op) => op.id !== sid);
        if (unconfirmedOps.length !== before) {
          syncPendingConfirmTrigger();
          emit();
          if (!pending.some((p) => p.id === sid)) {
            void refreshInternal({ silentOnError: true });
          }
        }
      }
    }
  };

  if (scopeKey && storageEvents && typeof storageEvents.addEventListener === 'function') {
    try {
      storageEvents.addEventListener('storage', handleStorageEvent);
    } catch {
      /* ignore */
    }
  }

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
      localDeletedGenById.set(sid, getLocalDeleteGen(sid) + 1);
      for (let i = 0; i < pending.length; i += 1) {
        if (pending[i].id === sid) {
          pending[i].inFlightKeepHidden = false;
        }
      }
      if (scopeKey) {
        const res = writeDeleteTombstone(scopeKey, sid, storage);
        if (!res.ok && res.error) {
          onError?.(res.error);
        }
      }
      unlockUnconfirmedForId(sid, { forceRemove: true });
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
      const startLocalDeleteGen = getLocalDeleteGen(sid);
      const startStorageTombstoneGen = scopeKey
        ? readDeleteTombstoneGen(scopeKey, sid, storage)
        : 0;
      return new Promise((resolve, reject) => {
        pending.push({
          id: sid,
          archived: Boolean(archived),
          opId: makeOpId(),
          resolve,
          reject,
          putSucceeded: false,
          putFrame: null,
          baseEpoch: serverFrame?.epoch,
          baseSeq: serverFrame ? serverFrame.seq : -1,
          inFlightKeepHidden: !archived && isHiddenNow,
          startLocalDeleteGen,
          startStorageTombstoneGen,
          wroteOwnWriteAhead: false,
          upgradePersistenceFailed: false,
          upgradePersistenceError: null,
        });
        emit();
        void drain();
      });
    },
    dispose() {
      disposed = true;
      rollbackGen += 1;
      wakeRetryWait();
      if (scopeKey && storageEvents && typeof storageEvents.removeEventListener === 'function') {
        try {
          storageEvents.removeEventListener('storage', handleStorageEvent);
        } catch {
          /* ignore */
        }
      }
      try {
        abortController?.abort();
      } catch {
        /* ignore */
      }
      const dropped = pending;
      pending = [];
      // NOTE: Do NOT wipe persisted per-item guards from storage on dispose so same-account
      // reload / re-entry restores protection on frame 0 (even when disposed mid-PUT or mid-confirm-GET)!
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

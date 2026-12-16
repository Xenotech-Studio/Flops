import test from 'node:test';
import assert from 'node:assert/strict';
import {
  LEGACY_ARCHIVE_STORAGE_KEY,
  computeArchivePartitions,
  computeEffectiveArchivedIds,
  readAccountLegacyOverlay,
  readLegacyRawArchivedIds,
  reconcileServerRemovalsIntoOverlay,
  reconcileServerSnapshotIntoOverlay,
  recordAccountLegacyLocalArchive,
  recordAccountLegacyRestore,
} from './legacyArchiveOverlay.js';

function makeMemoryStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    removeItem: (k) => { map.delete(k); },
    snapshot: () => Object.fromEntries(map.entries()),
  };
}

test('Finding 1: unknown account never leaks legacy IDs; only verified owned IDs apply', () => {
  const rawLegacy = JSON.stringify(['u1-conv', 'u2-conv', 'orphan']);
  const storage = makeMemoryStorage({ [LEGACY_ARCHIVE_STORAGE_KEY]: rawLegacy });
  const legacyRawIds = readLegacyRawArchivedIds(storage);

  // Unknown account -> empty set
  assert.deepEqual(
    [...computeEffectiveArchivedIds({
      accountScopeKey: '',
      serverArchivedIds: new Set(),
      ownedConversationIds: new Set(['u1-conv']),
      legacyRawIds,
      overlay: readAccountLegacyOverlay('', storage),
    })],
    [],
  );

  // Account u1 owns only u1-conv -> u2-conv and orphan NEVER leak into u1
  const u1Effective = computeEffectiveArchivedIds({
    accountScopeKey: 'origin|u1',
    serverArchivedIds: new Set(),
    ownedConversationIds: new Set(['u1-conv', 'u1-active']),
    legacyRawIds,
    overlay: readAccountLegacyOverlay('origin|u1', storage),
  });
  assert.deepEqual([...u1Effective], ['u1-conv']);

  // Original legacy key untouched
  assert.equal(storage.getItem(LEGACY_ARCHIVE_STORAGE_KEY), rawLegacy);
});

test('Finding 1: restore persists per-account without deleting legacy key or affecting other accounts', () => {
  const rawLegacy = JSON.stringify(['shared-legacy-1', 'shared-legacy-2']);
  const storage = makeMemoryStorage({ [LEGACY_ARCHIVE_STORAGE_KEY]: rawLegacy });
  const legacyRawIds = readLegacyRawArchivedIds(storage);

  let u1Overlay = readAccountLegacyOverlay('origin|u1', storage);
  u1Overlay = recordAccountLegacyRestore('origin|u1', 'shared-legacy-1', u1Overlay, storage);

  // Reload from storage for u1 -> shared-legacy-1 stays restored
  const u1Reloaded = readAccountLegacyOverlay('origin|u1', storage);
  const u1Effective = computeEffectiveArchivedIds({
    accountScopeKey: 'origin|u1',
    serverArchivedIds: new Set(),
    ownedConversationIds: new Set(['shared-legacy-1', 'shared-legacy-2']),
    legacyRawIds,
    overlay: u1Reloaded,
  });
  assert.deepEqual([...u1Effective], ['shared-legacy-2']);

  // Account u2 is unaffected by u1's restore
  const u2Effective = computeEffectiveArchivedIds({
    accountScopeKey: 'origin|u2',
    serverArchivedIds: new Set(),
    ownedConversationIds: new Set(['shared-legacy-1']),
    legacyRawIds,
    overlay: readAccountLegacyOverlay('origin|u2', storage),
  });
  assert.deepEqual([...u2Effective], ['shared-legacy-1']);

  // Original legacy localStorage key is NEVER deleted or modified
  assert.equal(storage.getItem(LEGACY_ARCHIVE_STORAGE_KEY), rawLegacy);
});

test('Finding 1: old-server local archive persists per-account without mutating legacy key', () => {
  const rawLegacy = JSON.stringify(['old-1']);
  const storage = makeMemoryStorage({ [LEGACY_ARCHIVE_STORAGE_KEY]: rawLegacy });
  const legacyRawIds = readLegacyRawArchivedIds(storage);

  let overlay = readAccountLegacyOverlay('origin|u1', storage);
  overlay = recordAccountLegacyLocalArchive('origin|u1', 'new-local-arch', overlay, storage);
  const reloaded = readAccountLegacyOverlay('origin|u1', storage);
  const effective = computeEffectiveArchivedIds({
    accountScopeKey: 'origin|u1',
    serverArchivedIds: new Set(),
    ownedConversationIds: new Set(['old-1', 'new-local-arch']),
    legacyRawIds,
    overlay: reloaded,
  });
  assert.deepEqual(new Set(effective), new Set(['old-1', 'new-local-arch']));
  assert.equal(storage.getItem(LEGACY_ARCHIVE_STORAGE_KEY), rawLegacy);
});

test('Finding 1: cross-device server restore automatically suppresses legacy resurrection', () => {
  const rawLegacy = JSON.stringify(['c1']);
  const storage = makeMemoryStorage({ [LEGACY_ARCHIVE_STORAGE_KEY]: rawLegacy });
  const legacyRawIds = readLegacyRawArchivedIds(storage);

  let overlay = readAccountLegacyOverlay('origin|u1', storage);
  // Server previously had c1 archived, then Mobile restored c1 -> server now empty
  overlay = reconcileServerRemovalsIntoOverlay({
    accountScopeKey: 'origin|u1',
    previousServerIds: new Set(['c1']),
    nextServerIds: new Set(),
    legacyRawIds,
    overlay,
    storage,
  });

  const effective = computeEffectiveArchivedIds({
    accountScopeKey: 'origin|u1',
    serverArchivedIds: new Set(),
    ownedConversationIds: new Set(['c1']),
    legacyRawIds,
    overlay,
  });
  assert.deepEqual([...effective], []);
  assert.equal(storage.getItem(LEGACY_ARCHIVE_STORAGE_KEY), rawLegacy);
});

test('R2 Finding 3A: cold start reconciles persisted observedServerIds against empty first frame without resurrecting restored item', () => {
  const rawLegacy = JSON.stringify(['c-restored-elsewhere', 'c-never-observed']);
  const storage = makeMemoryStorage({ [LEGACY_ARCHIVE_STORAGE_KEY]: rawLegacy });
  const legacyRawIds = readLegacyRawArchivedIds(storage);

  // Session 1: server snapshot includes c-restored-elsewhere -> persisted in observedServerIds
  let s1Overlay = readAccountLegacyOverlay('origin|u1', storage);
  s1Overlay = reconcileServerSnapshotIntoOverlay({
    accountScopeKey: 'origin|u1',
    nextServerIds: new Set(['c-restored-elsewhere']),
    legacyRawIds,
    overlay: s1Overlay,
    storage,
  });
  assert.ok(s1Overlay.observedServerIds.has('c-restored-elsewhere'));

  // Simulated browser cold start (fresh read from localStorage, zero in-memory prevServerIds):
  // User restored c-restored-elsewhere on Mobile while Web was closed -> server first frame is []!
  const coldOverlay = readAccountLegacyOverlay('origin|u1', storage);
  const reconciled = reconcileServerSnapshotIntoOverlay({
    accountScopeKey: 'origin|u1',
    nextServerIds: new Set(),
    legacyRawIds,
    overlay: coldOverlay,
    storage,
  });

  const parts = computeArchivePartitions({
    accountScopeKey: 'origin|u1',
    serverArchivedIds: new Set(),
    archiveSupported: true,
    ownedConversationIds: new Set(['c-restored-elsewhere', 'c-never-observed']),
    legacyRawIds,
    overlay: reconciled,
  });
  // Previously observed & restored elsewhere: NEVER resurrected!
  assert.equal(parts.effectiveArchivedIds.has('c-restored-elsewhere'), false);
  assert.equal(parts.legacyPendingIds.has('c-restored-elsewhere'), false);

  // Never observed on server: NOT silently dumped into active AND NOT pretended to be server-synced;
  // isolated into explicit legacyPendingIds for user decision!
  assert.equal(parts.effectiveArchivedIds.has('c-never-observed'), true);
  assert.equal(parts.syncedArchivedIds.has('c-never-observed'), false);
  assert.deepEqual([...parts.legacyPendingIds], ['c-never-observed']);

  // Other account u2 sees ZERO of u1's items when it does not own them
  const u2Parts = computeArchivePartitions({
    accountScopeKey: 'origin|u2',
    serverArchivedIds: new Set(),
    archiveSupported: true,
    ownedConversationIds: new Set(['u2-only']),
    legacyRawIds,
    overlay: readAccountLegacyOverlay('origin|u2', storage),
  });
  assert.equal(u2Parts.effectiveArchivedIds.size, 0);
  assert.equal(u2Parts.legacyPendingIds.size, 0);

  // Original legacy key NEVER deleted or modified
  assert.equal(storage.getItem(LEGACY_ARCHIVE_STORAGE_KEY), rawLegacy);
});

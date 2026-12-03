import test from 'node:test';
import assert from 'node:assert/strict';

import { parseInstant } from '../flowtask-core/utils/timezone.js';
import {
  filterAndSortArchivedByUpdatedAtDesc,
  sortByUpdatedAtDesc,
} from './conversationTimeSort.js';

function realUserInstantEpoch(value) {
  return parseInstant(value)?.getTime() ?? 0;
}

function legacyProjectSort(conversations) {
  const list = [...conversations];
  list.sort((a, b) => {
    const ta = realUserInstantEpoch(a.updated_at || 0);
    const tb = realUserInstantEpoch(b.updated_at || 0);
    return tb - ta;
  });
  return list;
}

function legacyArchivedSort(conversations, archivedIds) {
  const list = conversations.filter((c) => archivedIds.has(String(c.id)));
  list.sort((a, b) => {
    const ta = realUserInstantEpoch(a.updated_at);
    const tb = realUserInstantEpoch(b.updated_at);
    return tb - ta;
  });
  return list;
}

function makeRng(seed) {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(1664525, state) + 1013904223) >>> 0;
    return state / 0x100000000;
  };
}

test('matches legacy sort on missing, invalid, offset ISO, legacy Shanghai naive ISO, Date, and numeric epochs', () => {
  const items = [
    { id: '1', updated_at: undefined },
    { id: '2', updated_at: null },
    { id: '3', updated_at: '' },
    { id: '4', updated_at: '   ' },
    { id: '5', updated_at: 'not-a-timestamp' },
    { id: '6', updated_at: '2026-02-30T10:00:00' }, // invalid calendar day
    { id: '7', updated_at: 0 },
    { id: '8', updated_at: NaN },
    // Same exact instant in 3 representations -> must preserve input tie order (9, 10, 11)
    { id: '9', updated_at: '2026-12-01T18:00:00+08:00' },
    { id: '10', updated_at: '2026-12-01T10:00:00Z' },
    { id: '11', updated_at: '2026-12-01 18:00:00' }, // naive Shanghai -> 10:00Z
    // Earlier and later instants with various offsets & epoch units (seconds vs ms)
    { id: '12', updated_at: '2026-12-01T09:59:59Z' },
    { id: '13', updated_at: '2026-12-01T05:00:01-05:00' }, // 10:00:01Z
    { id: '14', updated_at: 1764583202 }, // epoch seconds
    { id: '15', updated_at: 1764583202000 }, // same instant in epoch ms -> tie after 14
    { id: '16', updated_at: new Date('2026-12-02T00:00:00Z') },
    { id: '17', updated_at: new Date('invalid') },
    { id: '18', updated_at: -1000 }, // pre-1970 epoch
  ];
  const snapshot = [...items];

  const actual = sortByUpdatedAtDesc(items, realUserInstantEpoch);
  const expected = legacyProjectSort(items);
  assert.deepEqual(actual, expected);
  assert.notEqual(actual, items);
  assert.deepEqual(items, snapshot);

  // Verify exact stability for both the 10:00Z 3-way tie and the epoch-0 invalid/missing ties
  const tiedIds = actual.filter((x) => ['9', '10', '11'].includes(x.id)).map((x) => x.id);
  assert.deepEqual(tiedIds, ['9', '10', '11']);
  const zeroIds = actual.filter((x) => ['1', '2', '3', '4', '5', '6', '7', '8', '17'].includes(x.id)).map((x) => x.id);
  assert.deepEqual(zeroIds, ['1', '2', '3', '4', '5', '6', '7', '8', '17']);
  // Pre-1970 negative epoch (-1000) sorts after epoch 0 (missing/invalid)
  assert.equal(actual[actual.length - 1].id, '18');
});

test('verifies O(N) parse count and zero parses for 0/1-element lists', () => {
  let calls = 0;
  const countingEpoch = (v) => {
    calls += 1;
    return realUserInstantEpoch(v);
  };

  assert.deepEqual(sortByUpdatedAtDesc([], countingEpoch), []);
  assert.deepEqual(sortByUpdatedAtDesc([{ id: 'solo', updated_at: '2026-12-01 10:00:00' }], countingEpoch), [
    { id: 'solo', updated_at: '2026-12-01 10:00:00' },
  ]);
  assert.equal(calls, 0);

  const n = 200;
  const list = Array.from({ length: n }, (_, i) => ({
    id: i,
    updated_at: `2026-11-${String(1 + (i % 28)).padStart(2, '0')} ${String(i % 24).padStart(2, '0')}:15:00`,
  }));
  sortByUpdatedAtDesc(list, countingEpoch);
  assert.equal(calls, n);

  // Archived filter + sort: 0 or 1 matched -> 0 parses; K matched -> K parses
  calls = 0;
  const oneArchived = new Set(['42']);
  const res1 = filterAndSortArchivedByUpdatedAtDesc(list, oneArchived, countingEpoch);
  assert.equal(res1.length, 1);
  assert.equal(calls, 0);

  const fiftyArchived = new Set(Array.from({ length: 50 }, (_, i) => String(i * 3)));
  const res50 = filterAndSortArchivedByUpdatedAtDesc(list, fiftyArchived, countingEpoch);
  assert.deepEqual(res50, legacyArchivedSort(list, fiftyArchived));
  assert.equal(calls, 50);
});

test('seeded differential fuzz parity across 80 mixed-format conversation lists', () => {
  const tzSuffixes = ['Z', '+08:00', '-05:00', '+00:00', ''];
  for (let seed = 1; seed <= 80; seed += 1) {
    const rand = makeRng(seed * 2246822519);
    const n = Math.floor(rand() * 80);
    const list = Array.from({ length: n }, (_, i) => {
      const pick = rand();
      let updated_at;
      if (pick < 0.1) updated_at = undefined;
      else if (pick < 0.15) updated_at = null;
      else if (pick < 0.2) updated_at = '';
      else if (pick < 0.25) updated_at = 'garbage';
      else if (pick < 0.32) updated_at = 0;
      else if (pick < 0.45) updated_at = 1700000000 + Math.floor(rand() * 100000);
      else {
        const day = String(1 + Math.floor(rand() * 28)).padStart(2, '0');
        const hr = String(Math.floor(rand() * 24)).padStart(2, '0');
        const mn = String(Math.floor(rand() * 60)).padStart(2, '0');
        const sep = rand() < 0.5 ? 'T' : ' ';
        const suf = tzSuffixes[Math.floor(rand() * tzSuffixes.length)];
        updated_at = `2026-11-${day}${sep}${hr}:${mn}:00${suf}`;
      }
      return { id: i, updated_at };
    });

    assert.deepEqual(sortByUpdatedAtDesc(list, realUserInstantEpoch), legacyProjectSort(list));

    const archivedIds = new Set();
    for (const item of list) {
      if (rand() < 0.35) archivedIds.add(String(item.id));
    }
    assert.deepEqual(
      filterAndSortArchivedByUpdatedAtDesc(list, archivedIds, realUserInstantEpoch),
      legacyArchivedSort(list, archivedIds),
    );
  }
});

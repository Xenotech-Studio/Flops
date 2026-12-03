import test from 'node:test';
import assert from 'node:assert/strict';

import { selectionRoots, resolveTreeSelection } from './treeSelectionModel.js';

/** Exact legacy implementations from useTreeSelection.js & TreeSelectionActions.jsx. */
function legacySelectionRoots(flat, ids) {
  const byId = new Map(flat.map((node) => [String(node.id), node]));
  const selected = new Set(ids.map(String).filter((id) => byId.has(id)));
  return [...selected].filter((id) => {
    let parent = byId.get(id)?.parentId;
    const seen = new Set([id]);
    while (parent != null && !seen.has(String(parent))) {
      const key = String(parent);
      if (selected.has(key)) return false;
      seen.add(key);
      parent = byId.get(key)?.parentId;
    }
    return true;
  });
}

function legacyResolveSelection(flat, ids) {
  const items = ids.map((id) => flat.find((node) => String(node.id) === String(id))).filter(Boolean);
  const roots = legacySelectionRoots(flat, items.map((node) => String(node.id)));
  const canDeleteRoots = items.length > 0 && roots.every((id) => flat.find((node) => String(node.id) === id)?.parentId != null);
  return { items, roots, canDeleteRoots };
}

test('preserves ordering, duplicate ids in items, deduplicated roots, missing ids, and numeric/string coercion', () => {
  const flat = [
    { id: 'root', parentId: null, name: 'Root' },
    { id: 10, parentId: 'root', name: 'Folder A' },
    { id: 11, parentId: 10, name: 'Child A1' },
    { id: '12', parentId: 11, name: 'Grandchild A1a' },
    { id: 20, parentId: 'root', name: 'Folder B' },
  ];

  // Duplicate ids (10 and '10'), missing id, null/undefined, descendant covered by ancestor 10
  const ids = [20, 'missing', 12, '10', 10, null, undefined, 11];
  const expected = legacyResolveSelection(flat, ids);
  const actual = resolveTreeSelection(flat, ids);
  assert.deepEqual(actual, expected);
  assert.deepEqual(actual.items.map((n) => n.name), ['Folder B', 'Grandchild A1a', 'Folder A', 'Folder A', 'Child A1']);
  assert.deepEqual(actual.roots, ['20', '10']);
  assert.equal(actual.canDeleteRoots, true);

  // Selecting root disables deletion (parentId == null)
  const withRoot = resolveTreeSelection(flat, ['10', 'root']);
  assert.deepEqual(withRoot, legacyResolveSelection(flat, ['10', 'root']));
  assert.equal(withRoot.roots.includes('root'), true);
  assert.equal(withRoot.canDeleteRoots, false);

  // Empty / all-missing selection
  assert.deepEqual(resolveTreeSelection(flat, []), { items: [], roots: [], canDeleteRoots: false });
  assert.deepEqual(resolveTreeSelection(flat, ['nope']), { items: [], roots: [], canDeleteRoots: false });
});

test('handles malformed cycles and orphan parentId without infinite loop', () => {
  const flat = [
    { id: 'self', parentId: 'self', name: 'Self Loop' },
    { id: 'a', parentId: 'b', name: 'Cycle A' },
    { id: 'b', parentId: 'a', name: 'Cycle B' },
    { id: 'c', parentId: 'a', name: 'Under Cycle' },
    { id: 'orphan', parentId: 'ghost-parent', name: 'Orphan' },
  ];

  for (const ids of [
    ['self'],
    ['a'],
    ['a', 'b'],
    ['c', 'b'],
    ['orphan', 'self'],
  ]) {
    assert.deepEqual(resolveTreeSelection(flat, ids), legacyResolveSelection(flat, ids), `ids=${ids.join(',')}`);
    assert.deepEqual(selectionRoots(flat, ids), legacySelectionRoots(flat, ids), `roots=${ids.join(',')}`);
  }
});

test('seeded fuzz differential parity across 80 synthetic trees and selection shapes', () => {
  let seed = 0x162026;
  const rand = () => {
    seed |= 0;
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };

  for (let trial = 0; trial < 80; trial++) {
    const n = 5 + Math.floor(rand() * 45);
    const flat = [];
    for (let i = 0; i < n; i++) {
      const id = rand() < 0.4 ? i : `n-${i}`;
      let parentId = null;
      if (i > 0) {
        const r = rand();
        if (r < 0.1) parentId = null; // extra root
        else if (r < 0.14) parentId = `missing-${i}`; // orphan
        else parentId = flat[Math.floor(rand() * i)].id;
      }
      flat.push({ id, parentId, name: `Node ${i}` });
    }
    const k = Math.floor(rand() * (n + 5));
    const ids = [];
    for (let j = 0; j < k; j++) {
      if (rand() < 0.15) ids.push(`absent-${j}`);
      else {
        const rawId = flat[Math.floor(rand() * n)].id;
        ids.push(rand() < 0.5 ? String(rawId) : rawId);
      }
    }

    assert.deepEqual(resolveTreeSelection(flat, ids), legacyResolveSelection(flat, ids), `trial=${trial}: resolve`);
    assert.deepEqual(selectionRoots(flat, ids), legacySelectionRoots(flat, ids), `trial=${trial}: roots`);
  }
});

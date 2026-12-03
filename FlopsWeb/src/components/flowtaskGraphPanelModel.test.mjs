import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  buildTaskByIdMap,
  EMPTY_MENU_EXTRAS,
  findTaskById,
} from './flowtaskGraphPanelModel.js';

function legacyFindTask(tasks, nodeId) {
  if (!nodeId || !Array.isArray(tasks)) return undefined;
  return tasks.find((x) => x && String(x.id) === String(nodeId));
}

test('buildTaskByIdMap and findTaskById preserve legacy first-match and coercion parity', () => {
  const firstDup = { id: '42', title: 'first' };
  const secondDup = { id: 42, title: 'second' };
  const numeric = { id: 7, title: 'seven' };
  const uuid = { id: '00000000-0000-4000-8000-000000000099', title: 'uuid' };
  const tasks = [null, undefined, firstDup, secondDup, numeric, uuid];
  const map = buildTaskByIdMap(tasks);

  assert.equal(findTaskById(map, '42'), firstDup);
  assert.equal(findTaskById(map, 42), firstDup);
  assert.equal(findTaskById(map, '7'), numeric);
  assert.equal(findTaskById(map, 7), numeric);
  assert.equal(findTaskById(map, uuid.id), uuid);
  assert.equal(findTaskById(map, ''), undefined);
  assert.equal(findTaskById(map, null), undefined);
  assert.equal(findTaskById(map, 'missing'), undefined);

  for (const probe of ['42', 42, '7', 7, uuid.id, '', null, undefined, 'missing']) {
    assert.equal(findTaskById(map, probe), legacyFindTask(tasks, probe));
  }
});

test('seeded fuzz differential parity for task lookup map across 80 synthetic task lists', () => {
  let seed = 20261202;
  const next = () => {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    return seed;
  };
  for (let trial = 0; trial < 80; trial += 1) {
    const n = next() % 60;
    const tasks = [];
    for (let i = 0; i < n; i += 1) {
      const idNum = next() % Math.max(1, Math.floor(n * 0.7));
      const id = (next() & 1) ? String(idNum) : idNum;
      tasks.push({ id, title: `t-${trial}-${i}` });
    }
    const map = buildTaskByIdMap(tasks);
    for (let q = 0; q < 20; q += 1) {
      const probe = (next() % 5 === 0) ? `miss-${q}` : ((next() & 1) ? String(next() % 50) : next() % 50);
      assert.equal(findTaskById(map, probe), legacyFindTask(tasks, probe));
    }
  }
});

test('FlowtaskProjectGraphPanel preserves memo boundaries, stable defaults, and timezone/userId propagation', () => {
  assert.ok(Array.isArray(EMPTY_MENU_EXTRAS) && EMPTY_MENU_EXTRAS.length === 0);
  assert.ok(Object.isFrozen(EMPTY_MENU_EXTRAS));

  const src = fs.readFileSync(new URL('./FlowtaskProjectGraphPanel.jsx', import.meta.url), 'utf8');
  assert.match(src, /const MemoFlowChart = memo\(/);
  assert.match(src, /const MemoTaskAgendaPanel = memo\(/);
  assert.match(src, /nodeContextMenuExtras = EMPTY_MENU_EXTRAS/);
  assert.match(src, /<MemoFlowChart[\s\S]*?timeZone=\{timeZone\}[\s\S]*?userId=\{userId\}/);
  assert.match(src, /<MemoTaskAgendaPanel[\s\S]*?timeZone=\{timeZone\}[\s\S]*?userId=\{userId\}/);
  assert.match(src, /export default memo\(FlowtaskProjectGraphPanel\);/);
});

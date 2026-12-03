import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  buildTaskByIdMap,
  computeCivilDayKey,
  EMPTY_MENU_EXTRAS,
  findTaskById,
  msUntilNextCivilDay,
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
  assert.match(src, /<MemoTaskAgendaPanel[\s\S]*?timeZone=\{timeZone\}[\s\S]*?userId=\{userId\}[\s\S]*?dayKey=\{agendaDayKey\}/);
  assert.match(src, /visibilitychange/);
  assert.match(src, /export default memo\(FlowtaskProjectGraphPanel\);/);
});

test('computeCivilDayKey and msUntilNextCivilDay handle midnight, cross-zone, DST, and leap boundaries', () => {
  // 2026-12-02T15:59:50Z is 23:59:50 in Asia/Shanghai (10s before Dec 3 midnight)
  const beforeShanghaiMidnight = new Date('2026-12-02T15:59:50.000Z');
  assert.equal(computeCivilDayKey('Asia/Shanghai', beforeShanghaiMidnight), '2026-12-02');
  assert.equal(msUntilNextCivilDay('Asia/Shanghai', beforeShanghaiMidnight), 10_250);

  // 20s later: 2026-12-03 00:00:10 in Asia/Shanghai
  const afterShanghaiMidnight = new Date('2026-12-02T16:00:10.000Z');
  assert.equal(computeCivilDayKey('Asia/Shanghai', afterShanghaiMidnight), '2026-12-03');
  assert.equal(msUntilNextCivilDay('Asia/Shanghai', afterShanghaiMidnight), 86_390_250);

  // Same instant in Pacific/Honolulu (UTC-10) is still 2026-12-02 06:00:10
  assert.equal(computeCivilDayKey('Pacific/Honolulu', afterShanghaiMidnight), '2026-12-02');
  assert.equal(msUntilNextCivilDay('Pacific/Honolulu', afterShanghaiMidnight), (18 * 3600 - 10) * 1000 + 250);

  // Leap year transition: 2028-02-28 23:00 UTC -> 1h before 2028-02-29 00:00 UTC
  const beforeLeapDay = new Date('2028-02-28T23:00:00.000Z');
  assert.equal(computeCivilDayKey('UTC', beforeLeapDay), '2028-02-28');
  assert.equal(msUntilNextCivilDay('UTC', beforeLeapDay), 3_600_250);

  // US DST spring-forward day (2026-03-08 is a 23-hour civil day in America/New_York)
  const dstSpringStart = new Date('2026-03-08T05:00:00.000Z'); // 00:00 EST
  assert.equal(computeCivilDayKey('America/New_York', dstSpringStart), '2026-03-08');
  assert.equal(msUntilNextCivilDay('America/New_York', dstSpringStart), 23 * 3600 * 1000 + 250);
});

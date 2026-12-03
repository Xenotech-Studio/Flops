import test from 'node:test';
import assert from 'node:assert/strict';

import {
  compareCoplannerProjectByName,
  partitionAndSortCoplannerProjects,
  sortCoplannerProjectsArchivedLast,
} from './coplannerProjectSort.js';

function legacyPartitionAndSort(projects) {
  const byName = (a, b) =>
    String(a?.name || '').localeCompare(String(b?.name || ''), 'zh-Hans-CN');
  const active = [];
  const archived = [];
  for (const p of Array.isArray(projects) ? projects : []) {
    if (p?.archived) archived.push(p);
    else active.push(p);
  }
  active.sort(byName);
  archived.sort(byName);
  return { activeProjects: active, archivedProjects: archived };
}

function legacySortArchivedLast(projects) {
  return [...(Array.isArray(projects) ? projects : [])].sort((a, b) => {
    const aa = a?.archived ? 1 : 0;
    const ab = b?.archived ? 1 : 0;
    if (aa !== ab) return aa - ab;
    return String(a?.name || '').localeCompare(String(b?.name || ''), 'zh-Hans-CN');
  });
}

function makeRng(seed) {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(1664525, state) + 1013904223) >>> 0;
    return state / 0x100000000;
  };
}

test('Intl.Collator("zh-Hans-CN") matches localeCompare across Chinese pinyin, ASCII, digits, punctuation, and NFD/NFC', () => {
  const samples = [
    '',
    ' ',
    '01 计划',
    '10 计划',
    '2 计划',
    'Alpha',
    'alpha',
    'Beta',
    'caf\u00e9',
    'cafe\u0301',
    '阿波罗',
    '北京项目',
    '成都',
    '重庆',
    '测试-A',
    '测试_B',
    '规划',
    '计划',
    '專案',
    '研发',
    '🚀 发布',
  ];
  for (const a of samples) {
    for (const b of samples) {
      const legacy = Math.sign(a.localeCompare(b, 'zh-Hans-CN'));
      const actual = Math.sign(compareCoplannerProjectByName({ name: a }, { name: b }));
      assert.equal(actual, legacy, `Mismatch for ${JSON.stringify(a)} vs ${JSON.stringify(b)}`);
    }
  }
});

test('preserves stability, non-mutation, nullish/empty names, and non-array inputs', () => {
  for (const bad of [null, undefined, '', 42, {}, []]) {
    assert.deepEqual(partitionAndSortCoplannerProjects(bad), legacyPartitionAndSort(bad));
    assert.deepEqual(sortCoplannerProjectsArchivedLast(bad), legacySortArchivedLast(bad));
  }

  const input = [
    { id: '1', name: '项目A', archived: false },
    { id: '2', name: '', archived: false },
    { id: '3', name: null, archived: false },
    { id: '4', name: undefined, archived: true },
    { id: '5', name: '项目A', archived: false },
    { id: '6', name: '北京', archived: true },
    { id: '7', name: '北京', archived: true },
    { id: '8', name: '阿法', archived: false },
    { id: '9', name: 'caf\u00e9', archived: false },
    { id: '10', name: 'cafe\u0301', archived: false },
    null,
  ];
  const snapshot = [...input];

  const actualPart = partitionAndSortCoplannerProjects(input);
  const expectedPart = legacyPartitionAndSort(input);
  assert.deepEqual(actualPart, expectedPart);
  assert.deepEqual(input, snapshot);
  // Exact object identity & tie order preserved
  assert.equal(actualPart.activeProjects.filter((p) => p?.name === '项目A').map((p) => p.id).join(','), '1,5');
  assert.equal(actualPart.archivedProjects.filter((p) => p?.name === '北京').map((p) => p.id).join(','), '6,7');

  const actualSorted = sortCoplannerProjectsArchivedLast(input);
  const expectedSorted = legacySortArchivedLast(input);
  assert.deepEqual(actualSorted, expectedSorted);
  assert.notEqual(actualSorted, input);
  assert.deepEqual(input, snapshot);
});

test('seeded differential fuzz parity across 80 random Chinese/ASCII project lists', () => {
  const pool = [
    '研发规划', '产品路线', '测试任务', '北京分部', '上海项目', '广州', '深圳',
    '重庆', '成都', '西安', '杭州', '阿法', '贝塔', 'Alpha', 'alpha', 'Beta',
    '01-阶段', '2-阶段', '10-阶段', 'caf\u00e9', 'cafe\u0301', '', null, undefined,
  ];
  for (let seed = 1; seed <= 80; seed += 1) {
    const rand = makeRng(seed * 2654435761);
    const n = Math.floor(rand() * 60);
    const list = Array.from({ length: n }, (_, i) => ({
      id: `p-${i}`,
      name: pool[Math.floor(rand() * pool.length)],
      archived: rand() < 0.3,
    }));
    assert.deepEqual(partitionAndSortCoplannerProjects(list), legacyPartitionAndSort(list));
    assert.deepEqual(sortCoplannerProjectsArchivedLast(list), legacySortArchivedLast(list));
  }
});

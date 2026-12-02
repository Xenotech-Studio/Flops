import test from 'node:test';
import assert from 'node:assert/strict';

import {
  compareSkillSlugEn,
  normalizeWorkspaceSkills,
  buildInstalledSkillEntries,
} from './settingsSkillsModel.js';

/** Exact legacy implementation from SettingsSkillsSection.jsx prior to Intl.Collator extraction. */
function legacyNormalizeWorkspaceSkills(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const slug = String(item.skill_slug ?? '').trim();
    if (!slug) continue;
    const row = {
      skill_slug: slug,
      skill_md_relative: String(item.skill_md_relative ?? '').trim(),
      description: String(item.description ?? '').trim(),
    };
    if (item.skill_source && typeof item.skill_source === 'object') row.skill_source = item.skill_source;
    out.push(row);
  }
  out.sort((a, b) => a.skill_slug.localeCompare(b.skill_slug, 'en'));
  return out;
}

function legacyBuildInstalledEntries(devices) {
  const out = [];
  for (const d of devices) {
    const ws = legacyNormalizeWorkspaceSkills(d.workspace_skills);
    for (const sk of ws) {
      out.push({
        ...sk,
        _device_name: String(d.device_name || d.device_id || '').trim() || '设备',
        _device_id: String(d.device_id || '').trim(),
        _online: Boolean(d.online),
      });
    }
  }
  out.sort((a, b) => a.skill_slug.localeCompare(b.skill_slug, 'en'));
  return out;
}

test('Intl.Collator("en") preserves exact ordering for ASCII case, non-numeric digits, punctuation, accents, and CJK', () => {
  const slugs = [
    'skill-10', 'skill-2', 'skill-1',
    'Beta', 'beta', 'BETA', 'alpha', 'Alpha',
    'a_b', 'a-b', 'a.b', 'a/b',
    'cafe', 'café', 'cafe\u0301', 'cafÉ',
    '中文技能', '拼音', 'z-last', '0-first',
  ];
  const raw = slugs.map((s, idx) => ({
    skill_slug: s,
    skill_md_relative: `skills/${idx}/SKILL.md`,
    description: `desc-${idx}`,
  }));

  const expected = legacyNormalizeWorkspaceSkills(raw);
  const actual = normalizeWorkspaceSkills(raw);
  assert.deepEqual(actual, expected);
  // Confirm default numeric: false ordering ('skill-10' before 'skill-2' in 'en')
  const pos10 = actual.findIndex((r) => r.skill_slug === 'skill-10');
  const pos2 = actual.findIndex((r) => r.skill_slug === 'skill-2');
  assert.ok(pos10 < pos2);
});

test('buildInstalledSkillEntries preserves stability across duplicate slugs, NFD/NFC ties, and multiple devices', () => {
  const devices = [
    {
      device_id: 'dev-1',
      device_name: 'MacBook Pro',
      online: true,
      workspace_skills: [
        null,
        { skill_slug: '   ', description: 'blank' },
        { skill_slug: 'zeta', description: 'd1-z1' },
        { skill_slug: 're\u0301sume', description: 'd1-nfd-first', skill_source: { source: 'github' } },
        { skill_slug: 'dup-skill', description: 'd1-dup-1' },
        { skill_slug: 'r\u00e9sume', description: 'd1-nfc-second' },
        { skill_slug: 'dup-skill', description: 'd1-dup-2' },
      ],
    },
    {
      device_id: 'dev-2',
      device_name: '',
      online: false,
      workspace_skills: [
        { skill_slug: 'dup-skill', description: 'd2-dup-1' },
        { skill_slug: 'alpha', description: 'd2-a1' },
        { skill_slug: 'r\u00e9sume', description: 'd2-nfc-third' },
      ],
    },
    {
      device_id: '',
      device_name: '',
      online: 0,
      workspace_skills: [
        { skill_slug: 'dup-skill', description: 'd3-dup-1', skill_source: 'not-an-object' },
      ],
    },
  ];

  const expected = legacyBuildInstalledEntries(devices);
  const actual = buildInstalledSkillEntries(devices);
  assert.deepEqual(actual, expected);

  // Verify exact key order on each row matches legacy spread order
  for (let i = 0; i < expected.length; i++) {
    assert.deepEqual(Object.keys(actual[i]), Object.keys(expected[i]));
  }

  // Verify exact stability order for duplicate slugs & NFD/NFC ties
  assert.deepEqual(
    actual.filter((r) => r.skill_slug === 'dup-skill').map((r) => `${r._device_name}:${r.description}`),
    ['MacBook Pro:d1-dup-1', 'MacBook Pro:d1-dup-2', 'dev-2:d2-dup-1', '设备:d3-dup-1'],
  );
  assert.deepEqual(
    actual.filter((r) => compareSkillSlugEn(r, { skill_slug: 'r\u00e9sume' }) === 0).map((r) => r.description),
    ['d1-nfd-first', 'd1-nfc-second', 'd2-nfc-third'],
  );
});

test('seeded fuzz differential parity across 50 multi-device skill inventories', () => {
  let seed = 0x112026;
  const rand = () => {
    seed |= 0;
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const pool = [
    'alpha', 'Alpha', 'ALPHA', 'beta-1', 'beta-2', 'beta-10',
    'cafe', 'caf\u00e9', 'cafe\u0301', 'doc_edit', 'doc-edit',
    'search', 'Search', '技能A', '技能B', '  spaced  ', '',
  ];

  for (let trial = 0; trial < 50; trial++) {
    const numDevices = 1 + Math.floor(rand() * 5);
    const devices = [];
    for (let d = 0; d < numDevices; d++) {
      const nSkills = Math.floor(rand() * 25);
      const ws = [];
      for (let s = 0; s < nSkills; s++) {
        ws.push({
          skill_slug: pool[Math.floor(rand() * pool.length)],
          skill_md_relative: `p/${d}/${s}`,
          description: `t${trial}-d${d}-s${s}`,
          ...(rand() < 0.4 ? { skill_source: { source: 'flopshub', id: s } } : null),
        });
      }
      devices.push({
        device_id: `dev-${d}`,
        device_name: rand() < 0.7 ? `Host-${d}` : '',
        online: rand() < 0.5,
        workspace_skills: ws,
      });
    }
    assert.deepEqual(buildInstalledSkillEntries(devices), legacyBuildInstalledEntries(devices), `trial=${trial}`);
  }
});

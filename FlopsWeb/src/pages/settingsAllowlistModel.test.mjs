import test from 'node:test';
import assert from 'node:assert/strict';

import {
  OFFICIAL_OWNER,
  getAllowlistProviderKeyFromModelId,
  groupModelsByProvider,
  marketIdOf,
  ownerOf,
  providerKeyLabel,
} from '../utils/models.js';
import { buildAllowlistCatalogModel } from './settingsAllowlistModel.js';

function legacyGetAllowlistProviderKey(modelId) {
  if (!modelId || typeof modelId !== 'string') return 'other';
  const owner = ownerOf(modelId);
  const market = marketIdOf(modelId);
  if (market.startsWith('flops/')) return 'flops';
  if (owner === OFFICIAL_OWNER) return 'official';
  if (market.startsWith('openrouter/')) return 'openrouter';
  if (market.startsWith('openai/')) return 'openai';
  if (market.startsWith('minimax/')) return 'minimax';
  if (market.startsWith('dashscope/')) return 'dashscope';
  if (market.startsWith('deepseek/')) return 'deepseek';
  if (market.startsWith('boundlessai/')) return 'boundlessai';
  if (market.startsWith('aiprimetech/')) return 'aiprimetech';
  if (market.startsWith('kimicode/')) return 'kimicode';
  if (market.startsWith('zhipu-coding/')) return 'zhipu-coding';
  if (market.startsWith('zhipu/')) return 'zhipu';
  if (market.startsWith('compshare-coding/')) return 'compshare-coding';
  if (market.startsWith('compshare/')) return 'compshare';
  if (market.startsWith('suanli/')) return 'suanli';
  if (market.startsWith('suanli-guochan/')) return 'suanli-guochan';
  if (market.startsWith('codex/')) return 'codex';
  if (market.startsWith('siwc/')) return 'siwc';
  return 'other';
}

function legacyAllowlistProjection(cfg, selectedIds, providerKeys) {
  if (!cfg || typeof cfg !== 'object') return null;
  const allModels = cfg.all_models || {};
  const groups = groupModelsByProvider(allModels);
  const catalog = cfg.allowlist_provider_catalog || [];
  const orderKeys =
    catalog.length > 0
      ? catalog.map((e) => e && e.key).filter(Boolean)
      : [...new Set(Object.keys(groups))].sort();
  const byokProviderKeys = orderKeys.filter(
    (k) => k !== 'official' && k !== 'flops' && k !== 'other' && k !== 'siwc' && k !== 'codex',
  );
  const siwcInfo = cfg.siwc || {};
  const siwcConnected = !!siwcInfo.connected;
  const providerKeyStatus = cfg.provider_key_status || {};
  const configuredProviders = Object.keys(providerKeyStatus);
  const shownByok = byokProviderKeys.filter((p) => configuredProviders.includes(p));
  const visibleKeys = orderKeys.filter(
    (pk) =>
      pk === 'official' ||
      pk === 'flops' ||
      shownByok.includes(pk) ||
      (pk === 'siwc' && siwcConnected) ||
      (pk === 'codex' && cfg.codex?.connected),
  );
  const addableProviders = [
    ...byokProviderKeys.filter((p) => !shownByok.includes(p)),
    ...(siwcConnected && (groups.siwc || []).length > 0 ? [] : ['siwc']),
  ];
  const sections = [];
  for (const pk of visibleKeys) {
    if (pk === 'xai') {
      sections.push({ pk: 'xai', special: true });
      continue;
    }
    const entries = groups[pk] || [];
    const connectedSubscription =
      (pk === 'siwc' && siwcConnected) || (pk === 'codex' && !!cfg.codex?.connected);
    if (entries.length === 0 && !connectedSubscription) continue;
    sections.push({
      pk,
      title: providerKeyLabel(catalog, pk),
      vendorChecked: (providerKeys || []).includes(pk),
      isByok: byokProviderKeys.includes(pk),
      rows: entries.map(([label, mid]) => ({
        label,
        mid,
        market: marketIdOf(mid),
        checked: selectedIds.includes(mid),
        vendorAllowed: (providerKeys || []).includes(legacyGetAllowlistProviderKey(mid)),
      })),
    });
  }
  return { visibleKeys, addableProviders, sections };
}

function modelAllowlistProjection(cfg, selectedIds, providerKeys) {
  const model = buildAllowlistCatalogModel(cfg);
  if (!model) return null;
  const selectedSet = new Set(selectedIds);
  const providerSet = new Set(providerKeys || []);
  const sections = [];
  for (const pk of model.visibleKeys) {
    if (pk === 'xai') {
      sections.push({ pk: 'xai', special: true });
      continue;
    }
    const entries = model.groups[pk] || [];
    const connectedSubscription =
      (pk === 'siwc' && model.siwcConnected) || (pk === 'codex' && model.codexConnected);
    if (entries.length === 0 && !connectedSubscription) continue;
    const vendorChecked = providerSet.has(pk);
    sections.push({
      pk,
      title: model.providerLabelsByKey.get(pk) || pk,
      vendorChecked,
      isByok: model.byokProviderKeySet.has(pk),
      rows: entries.map(([label, mid, market]) => ({
        label,
        mid,
        market,
        checked: selectedSet.has(mid),
        vendorAllowed: vendorChecked,
      })),
    });
  }
  return { visibleKeys: model.visibleKeys, addableProviders: model.addableProviders, sections };
}

function makeRng(seed) {
  let s = seed >>> 0;
  return () => {
    s = (Math.imul(1664525, s) + 1013904223) >>> 0;
    return s / 0x100000000;
  };
}

test('getAllowlistProviderKeyFromModelId Set lookup matches legacy across all prefixes and edge cases', () => {
  const samples = [
    '', null, undefined, 123, 'plain-model', '/openrouter/m', 'openrouter',
    'flops/qwen3:8b', `${OFFICIAL_OWNER}:flops/qwen3`, `${OFFICIAL_OWNER}:openai/gpt-5`,
    `${OFFICIAL_OWNER}:deepseek/v3`, 'steven:openrouter/claude', 'steven:minimax/m1',
    'steven:dashscope/qwen', 'steven:deepseek/r1', 'steven:boundlessai/b1',
    'steven:aiprimetech/a1', 'steven:kimicode/k1', 'steven:zhipu-coding/glm',
    'steven:zhipu/glm', 'steven:compshare-coding/c1', 'steven:compshare/c2',
    'steven:suanli/s1', 'steven:suanli-guochan/s2', 'steven:codex/o3',
    'steven:siwc/gpt-5', 'steven:openai/gpt-6.2-sol', 'steven:openrouter/openai/gpt-5.4',
    'steven:unknown-vendor/m1', '  flops/trimmed  ',
  ];
  for (const s of samples) {
    assert.equal(getAllowlistProviderKeyFromModelId(s), legacyGetAllowlistProviderKey(s), `mismatch for ${String(s)}`);
  }
});

test('buildAllowlistCatalogModel matches legacy on edge cases (null, empty catalog, duplicate/falsy labels, SIWC/Codex/xai)', () => {
  assert.equal(buildAllowlistCatalogModel(null), null);
  assert.equal(buildAllowlistCatalogModel(undefined), null);

  const edgeConfigs = [
    // Empty catalog fallback
    {
      all_models: { 'M1': 'flops_official:openai/gpt-5', 'M2': 'u1:deepseek/r1', 'M3': 'flops/qwen' },
      allowlist_provider_catalog: [],
      provider_key_status: { deepseek: { ok: true } },
    },
    // Malformed non-empty catalog
    {
      all_models: { 'M1': 'flops_official:openai/gpt-5' },
      allowlist_provider_catalog: [null, {}, { key: '' }],
      provider_key_status: {},
    },
    // Duplicate key with falsy first label + SIWC connected with empty models + Codex connected + xai
    {
      all_models: { 'M1': 'u1:openrouter/claude', 'M2': 'flops_official:openai/gpt-5' },
      allowlist_provider_catalog: [
        { key: 'official', label: '' },
        { key: 'official', label: 'Should Not Override First Match' },
        { key: 'openrouter', label: 'OpenRouter' },
        { key: 'siwc', label: 'ChatGPT' },
        { key: 'codex', label: 'Codex' },
        { key: 'xai', label: 'xAI' },
        { key: 'deepseek', label: 'DeepSeek' },
      ],
      provider_key_status: { openrouter: { ok: true }, xai: { ok: true } },
      siwc: { connected: true, email: 'a@b.c' },
      codex: { connected: true },
    },
    // SIWC connected WITH models (excluded from addableProviders)
    {
      all_models: { 'S1': 'u1:siwc/gpt-5' },
      allowlist_provider_catalog: [{ key: 'siwc', label: 'ChatGPT' }],
      provider_key_status: {},
      siwc: { connected: true },
    },
  ];

  for (const cfg of edgeConfigs) {
    const selectedIds = ['flops_official:openai/gpt-5', 'u1:openrouter/claude'];
    const providerKeys = ['official', 'openrouter', 'siwc'];
    assert.deepEqual(
      modelAllowlistProjection(cfg, selectedIds, providerKeys),
      legacyAllowlistProjection(cfg, selectedIds, providerKeys),
    );
  }
});

test('seeded differential fuzz parity across 60 synthetic model allowlist configs', () => {
  const rng = makeRng(2026120241);
  const keys = [
    'official', 'flops', 'openrouter', 'openai', 'deepseek', 'dashscope', 'zhipu', 'zhipu-coding',
    'minimax', 'kimicode', 'codex', 'siwc', 'xai', 'other',
  ];
  for (let trial = 0; trial < 60; trial += 1) {
    const useCatalog = rng() > 0.15;
    const catalog = useCatalog
      ? keys.filter(() => rng() > 0.2).map((k) => ({ key: k, label: rng() > 0.2 ? `Lbl-${k}` : '' }))
      : [];
    const allModels = {};
    const mCount = Math.floor(rng() * 45);
    const mids = [];
    for (let i = 0; i < mCount; i += 1) {
      const pk = keys[Math.floor(rng() * keys.length)];
      const mid = pk === 'official'
        ? `${OFFICIAL_OWNER}:openai/m-${i}`
        : pk === 'flops'
          ? `flops/m-${i}`
          : pk === 'other'
            ? `u1:custom/m-${i}`
            : `u1:${pk}/m-${i}`;
      allModels[`Model ${i}`] = mid;
      mids.push(mid);
    }
    const providerKeyStatus = {};
    for (const k of keys) {
      if (rng() > 0.5) providerKeyStatus[k] = { ok: true };
    }
    const cfg = {
      all_models: allModels,
      allowlist_provider_catalog: catalog,
      provider_key_status: providerKeyStatus,
      siwc: { connected: rng() > 0.5 },
      codex: { connected: rng() > 0.5 },
    };
    const selectedIds = mids.filter(() => rng() > 0.4);
    const providerKeys = keys.filter(() => rng() > 0.4);
    assert.deepEqual(
      modelAllowlistProjection(cfg, selectedIds, providerKeys),
      legacyAllowlistProjection(cfg, selectedIds, providerKeys),
      `fuzz trial ${trial} failed`,
    );
  }
});

test('OpenAI official API BYOK groups under openai, distinct from openrouter/siwc/codex/official', () => {
  assert.equal(getAllowlistProviderKeyFromModelId('alice:openai/gpt-6.2-sol'), 'openai');
  assert.equal(getAllowlistProviderKeyFromModelId('alice:openrouter/openai/gpt-5.4'), 'openrouter');
  assert.equal(getAllowlistProviderKeyFromModelId('alice:siwc/gpt-6.1-sol'), 'siwc');
  assert.equal(getAllowlistProviderKeyFromModelId('alice:codex/gpt-6.2-astra'), 'codex');
  assert.equal(getAllowlistProviderKeyFromModelId(`${OFFICIAL_OWNER}:openai/gpt-6-luna`), 'official');

  const baseCfg = {
    all_models: {
      'OpenAI · GPT-6.2 Sol': 'alice:openai/gpt-6.2-sol',
      'OpenAI · GPT-6 Luna': 'alice:openai/gpt-6-luna',
      'GPT-5.4': 'alice:openrouter/openai/gpt-5.4',
    },
    allowlist_provider_catalog: [
      { key: 'official', label: '订阅' },
      { key: 'openrouter', label: 'OpenRouter' },
      { key: 'openai', label: 'OpenAI 官方 API' },
      { key: 'siwc', label: 'ChatGPT 订阅（Sign in with ChatGPT）' },
      { key: 'codex', label: 'Codex 订阅' },
    ],
  };

  // Unconfigured: openai is addable in "添加订阅", not visible as an active card.
  const unconfigured = buildAllowlistCatalogModel({ ...baseCfg, provider_key_status: {} });
  assert.ok(unconfigured.addableProviders.includes('openai'));
  assert.ok(!unconfigured.visibleKeys.includes('openai'));
  assert.equal(unconfigured.groups.openai.length, 2);

  // Configured: openai moves to visibleKeys with BYOK key-config controls.
  const configured = buildAllowlistCatalogModel({
    ...baseCfg,
    provider_key_status: { openai: { configured: true, hint: '••••abcd' } },
  });
  assert.ok(!configured.addableProviders.includes('openai'));
  assert.ok(configured.visibleKeys.includes('openai'));
  assert.ok(configured.byokProviderKeySet.has('openai'));
  assert.equal(configured.providerLabelsByKey.get('openai'), 'OpenAI 官方 API');
});

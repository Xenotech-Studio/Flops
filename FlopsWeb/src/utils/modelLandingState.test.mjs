import test from 'node:test';
import assert from 'node:assert/strict';

import {
  createEmptyModelConfigSnapshot,
  deriveModelLandingState,
  formatReadySourceCaption,
  mergeSelectModelConfigSnapshot,
  modelConfigSnapshotFromApiData,
  resolveLandingLanguage,
} from './modelLandingState.js';

const BASE_CATALOG = [
  { key: 'official', label: '股东订阅' },
  { key: 'deepseek', label: 'DeepSeek' },
  { key: 'openrouter', label: 'OpenRouter' },
  { key: 'siwc', label: 'ChatGPT 订阅' },
  { key: 'codex', label: 'Codex 订阅' },
];

test('loading state while initial /models/config fetch is in flight', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loading',
    snapshot: { available_models: {} },
  });
  assert.equal(st.kind, 'loading');
  assert.equal(st.needsSetup, false);
  assert.equal(st.primaryAction, null);
});

test('error state when /models/config fails before any model is loaded', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'error',
    fetchError: 'HTTP 503',
    snapshot: { available_models: {} },
  });
  assert.equal(st.kind, 'error');
  assert.equal(st.needsSetup, false);
  assert.equal(st.primaryAction, 'retry');
  assert.equal(st.fetchError, 'HTTP 503');
});

test('background refresh error does not override already-ready models', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'error',
    fetchError: 'Network error',
    snapshot: {
      available_models: { 'DeepSeek V4 Pro': 'flops_official:deepseek/deepseek-v4-pro' },
      selected_model: 'flops_official:deepseek/deepseek-v4-pro',
      official_subscription: { subscribed: true, tier: 'shareholder', tier_label: '股东订阅' },
    },
  });
  assert.equal(st.kind, 'ready');
  assert.equal(st.needsSetup, false);
  assert.deepEqual(st.sources, ['official']);
});

test('ready state with official subscription only', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: {
      available_models: {
        '订阅 · DeepSeek V4 Pro': 'flops_official:deepseek/deepseek-v4-pro',
      },
      selected_model: 'flops_official:deepseek/deepseek-v4-pro',
      official_subscription: { subscribed: true, tier: 'shareholder', tier_label: '股东订阅' },
      provider_key_status: {},
    },
  });
  assert.equal(st.kind, 'ready');
  assert.equal(st.hasOfficialSubscription, true);
  assert.deepEqual(st.sources, ['official']);
  assert.equal(formatReadySourceCaption(st, 'zh'), '股东订阅');
  assert.equal(formatReadySourceCaption(st, 'en'), '股东订阅');
});

test('ready state with BYOK API key only', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: {
      available_models: { 'DeepSeek Chat': 'alice:deepseek/deepseek-chat' },
      selected_model: 'alice:deepseek/deepseek-chat',
      official_subscription: { subscribed: false, tier: 'none', tier_label: '' },
      provider_key_status: { deepseek: { configured: true } },
      allowlist_provider_catalog: BASE_CATALOG,
    },
  });
  assert.equal(st.kind, 'ready');
  assert.equal(st.hasOfficialSubscription, false);
  assert.deepEqual(st.sources, ['byok']);
  assert.equal(formatReadySourceCaption(st, 'zh'), '自有 API Key');
  assert.equal(formatReadySourceCaption(st, 'en'), 'API Key (BYOK)');
});

test('ready state with SIWC OAuth subscription only', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: {
      available_models: { 'GPT-5': 'alice:siwc/gpt-5' },
      selected_model: 'alice:siwc/gpt-5',
      siwc: { connected: true, email: 'a@example.com' },
    },
  });
  assert.equal(st.kind, 'ready');
  assert.deepEqual(st.sources, ['siwc']);
  assert.equal(formatReadySourceCaption(st, 'zh'), 'ChatGPT 订阅');
  assert.equal(formatReadySourceCaption(st, 'en'), 'ChatGPT subscription');
});

test('unconfigured brand-new user with zero models and no credentials', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: {
      available_models: {},
      selected_model: '',
      official_subscription: { subscribed: false, tier: 'none', tier_label: '' },
      provider_key_status: {},
      siwc: { connected: false },
      codex: { connected: false },
      flops_online_model_ids: [],
      allowlist_provider_catalog: BASE_CATALOG,
    },
  });
  assert.equal(st.kind, 'unconfigured');
  assert.equal(st.needsSetup, true);
  assert.equal(st.primaryAction, 'add-provider');
});

test('user with only specialist xai key is still unconfigured for chat', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: {
      available_models: {},
      selected_model: '',
      official_subscription: { subscribed: false, tier: 'none', tier_label: '' },
      provider_key_status: { xai: { configured: true } },
    },
  });
  assert.equal(st.kind, 'unconfigured');
  assert.equal(st.configuredByokProviders.length, 0);
});

test('siwc_needs_reauth matches real backend payload (connected: false, needs_reauth: true)', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: {
      available_models: {},
      selected_model: '',
      official_subscription: { subscribed: false, tier: 'none', tier_label: '' },
      provider_key_status: {},
      siwc: {
        connected: false,
        needs_reauth: true,
        message: 'ChatGPT 授权已失效，请重新登录',
        email: 'a@example.com',
        models: [],
      },
    },
  });
  assert.equal(st.kind, 'siwc_needs_reauth');
  assert.equal(st.needsSetup, true);
  assert.equal(st.primaryAction, 'siwc');
});

test('provider_key_status entry with configured: false is not treated as configured', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: {
      available_models: {},
      selected_model: '',
      official_subscription: { subscribed: false, tier: 'none', tier_label: '' },
      provider_key_status: { deepseek: { configured: false } },
    },
  });
  assert.equal(st.kind, 'unconfigured');
  assert.equal(st.configuredByokProviders.length, 0);
});

test('configured_none_enabled when official subscription exists but all models are unchecked', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: {
      available_models: {},
      selected_model: '',
      official_subscription: { subscribed: true, tier: 'founder', tier_label: '创始人订阅' },
      provider_key_status: {},
    },
  });
  assert.equal(st.kind, 'configured_none_enabled');
  assert.equal(st.needsSetup, true);
  assert.equal(st.primaryAction, 'models');
  assert.equal(st.officialTierLabel, '创始人订阅');
});

test('configured_none_enabled when BYOK key exists but all models are unchecked', () => {
  const st = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: {
      available_models: {},
      selected_model: '',
      official_subscription: { subscribed: false, tier: 'none', tier_label: '' },
      provider_key_status: { openrouter: { configured: true } },
      allowlist_provider_catalog: BASE_CATALOG,
    },
  });
  assert.equal(st.kind, 'configured_none_enabled');
  assert.equal(st.needsSetup, true);
  assert.equal(st.primaryAction, 'models');
  assert.deepEqual(st.configuredByokLabels, ['OpenRouter']);
});

test('unauthenticated falls back safely without setup prompts', () => {
  const st = deriveModelLandingState({
    authenticated: false,
    fetchStatus: 'idle',
    snapshot: { available_models: {} },
  });
  assert.equal(st.kind, 'ready');
  assert.equal(st.needsSetup, false);
});

test('resolveLandingLanguage honors explicit language overrides', () => {
  assert.equal(resolveLandingLanguage('zh'), 'zh');
  assert.equal(resolveLandingLanguage('en'), 'en');
});

test('ready state recognizes unknown new BYOK provider via server model_provider_keys and old-server catalog fallback', () => {
  const withServerMap = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: {
      available_models: { 'Acme Nova 9': 'alice:acmecloud/nova-9' },
      selected_model: 'alice:acmecloud/nova-9',
      model_provider_keys: { 'alice:acmecloud/nova-9': 'acmecloud' },
      provider_key_status: { acmecloud: { configured: true, hint: '••••1234' } },
      allowlist_provider_catalog: [{ key: 'acmecloud', label: 'Acme Cloud' }],
    },
  });
  assert.equal(withServerMap.kind, 'ready');
  assert.deepEqual(withServerMap.sources, ['byok']);
  assert.deepEqual(withServerMap.configuredByokLabels, ['Acme Cloud']);

  const oldServerCatalogOnly = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: {
      available_models: { 'Acme Nova 9': 'alice:acmecloud/nova-9' },
      selected_model: 'alice:acmecloud/nova-9',
      provider_key_status: { acmecloud: { configured: true, hint: '••••1234' } },
      allowlist_provider_catalog: [{ key: 'acmecloud', label: 'Acme Cloud' }],
    },
  });
  assert.equal(oldServerCatalogOnly.kind, 'ready');
  assert.deepEqual(oldServerCatalogOnly.sources, ['byok']);
});

test('Chat snapshot lifecycle preserves & refreshes model_provider_keys across load, select, old server, and logout reset', () => {
  const empty = createEmptyModelConfigSnapshot();
  assert.deepEqual(empty.model_provider_keys, {});
  assert.deepEqual(empty.allowlist_provider_catalog, []);

  const initial = modelConfigSnapshotFromApiData({
    available_models: { 'OpenAI · Sol': 'alice:openai/gpt-6.2-sol' },
    selected_model: 'alice:openai/gpt-6.2-sol',
    selected_model_label: 'OpenAI · Sol',
    model_provider_keys: { 'alice:openai/gpt-6.2-sol': 'openai' },
    allowlist_provider_catalog: [{ key: 'openai', label: 'OpenAI 官方 API' }],
    provider_key_status: { openai: { configured: true } },
  });
  assert.deepEqual(initial.model_provider_keys, { 'alice:openai/gpt-6.2-sol': 'openai' });

  const afterSelect = mergeSelectModelConfigSnapshot(
    initial,
    {
      available_models: { 'Acme · Nova 9': 'alice:opaque-acme-9' },
      selected_model: 'alice:opaque-acme-9',
      selected_model_label: 'Acme · Nova 9',
      model_provider_keys: { 'alice:opaque-acme-9': 'acmecloud' },
      allowlist_provider_catalog: [{ key: 'acmecloud', label: 'Acme Cloud' }],
    },
    'alice:opaque-acme-9',
    'Acme · Nova 9',
  );
  assert.deepEqual(afterSelect.model_provider_keys, { 'alice:opaque-acme-9': 'acmecloud' });
  const landing = deriveModelLandingState({
    authenticated: true,
    fetchStatus: 'loaded',
    snapshot: afterSelect,
  });
  assert.equal(landing.kind, 'ready');
  assert.deepEqual(landing.sources, ['byok']);

  const afterOldServerSelect = mergeSelectModelConfigSnapshot(
    afterSelect,
    {
      selected_model: 'alice:opaque-acme-9',
      selected_model_label: 'Acme · Nova 9',
    },
    'alice:opaque-acme-9',
    'Acme · Nova 9',
  );
  assert.deepEqual(afterOldServerSelect.model_provider_keys, { 'alice:opaque-acme-9': 'acmecloud' });
});

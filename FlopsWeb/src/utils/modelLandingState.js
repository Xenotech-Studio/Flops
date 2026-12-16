import { getAllowlistProviderKeyFromModelId, providerKeyLabel } from './models.js';

/** Specialist-only BYOK providers (not usable as chat conversation models). */
const NON_CHAT_BYOK_PROVIDERS = new Set(['xai']);

function isPlainObject(v) {
  return Boolean(v && typeof v === 'object' && !Array.isArray(v));
}

export function createEmptyModelConfigSnapshot() {
  return {
    model_price_reference: {},
    selected_model: null,
    selected_model_label: null,
    available_models: {},
    model_thinking_strengths: {},
    model_speed_modes: null,
    model_capabilities: {},
    model_provider_keys: {},
    official_subscription: {},
    provider_key_status: {},
    siwc: {},
    codex: {},
    flops_online_model_ids: [],
    allowlist_provider_catalog: [],
  };
}

export function modelConfigSnapshotFromApiData(data) {
  if (!isPlainObject(data)) return null;
  const sel = typeof data.selected_model === 'string' ? data.selected_model : null;
  const label = typeof data.selected_model_label === 'string' ? data.selected_model_label : sel;
  return {
    model_price_reference: isPlainObject(data.model_price_reference) ? data.model_price_reference : {},
    selected_model: sel,
    selected_model_label: label,
    available_models: isPlainObject(data.available_models) ? data.available_models : {},
    model_thinking_strengths: isPlainObject(data.model_thinking_strengths) ? data.model_thinking_strengths : {},
    model_speed_modes: isPlainObject(data.model_speed_modes) ? data.model_speed_modes : null,
    model_capabilities: isPlainObject(data.model_capabilities) ? data.model_capabilities : {},
    model_provider_keys: isPlainObject(data.model_provider_keys) ? data.model_provider_keys : {},
    model_context_window_info: isPlainObject(data.model_context_window_info) ? data.model_context_window_info : {},
    model_context_window_default_info: data.model_context_window_default_info,
    official_subscription: isPlainObject(data.official_subscription) ? data.official_subscription : {},
    provider_key_status: isPlainObject(data.provider_key_status) ? data.provider_key_status : {},
    siwc: isPlainObject(data.siwc) ? data.siwc : {},
    codex: isPlainObject(data.codex) ? data.codex : {},
    flops_online_model_ids: Array.isArray(data.flops_online_model_ids) ? data.flops_online_model_ids : [],
    allowlist_provider_catalog: Array.isArray(data.allowlist_provider_catalog) ? data.allowlist_provider_catalog : [],
  };
}

/**
 * 合并 `POST /api/models/select` 响应到当前 Chat `modelConfigSnapshot`：
 * 保留并同步刷新 `model_provider_keys`、`allowlist_provider_catalog` 及能力/思考/速度表，
 * 旧版服务端未返回某字段时沿用旧快照，不丢弃已有分类与能力信息。
 */
export function mergeSelectModelConfigSnapshot(prev, data, fallbackModel, fallbackLabel) {
  const s = prev || createEmptyModelConfigSnapshot();
  const sel = typeof data?.selected_model === 'string' ? data.selected_model : fallbackModel;
  const label =
    typeof data?.selected_model_label === 'string'
      ? data.selected_model_label
      : fallbackLabel ?? sel;
  return {
    ...s,
    model_price_reference: isPlainObject(data?.model_price_reference)
      ? data.model_price_reference
      : s.model_price_reference,
    selected_model: sel,
    selected_model_label: label,
    available_models: isPlainObject(data?.available_models) ? data.available_models : s.available_models,
    model_capabilities: isPlainObject(data?.model_capabilities) ? data.model_capabilities : s.model_capabilities,
    model_thinking_strengths: isPlainObject(data?.model_thinking_strengths)
      ? data.model_thinking_strengths
      : s.model_thinking_strengths,
    model_speed_modes: isPlainObject(data?.model_speed_modes) ? data.model_speed_modes : s.model_speed_modes,
    model_provider_keys: isPlainObject(data?.model_provider_keys)
      ? data.model_provider_keys
      : s.model_provider_keys,
    allowlist_provider_catalog: Array.isArray(data?.allowlist_provider_catalog)
      ? data.allowlist_provider_catalog
      : s.allowlist_provider_catalog,
  };
}

/**
 * Resolve UI language for logged-in Chat landing surfaces without introducing
 * any new persistence key: honors existing `flops_public_language` preference,
 * falling back to `navigator.language`.
 */
export function resolveLandingLanguage(explicitLang) {
  if (explicitLang === 'zh' || explicitLang === 'en') return explicitLang;
  try {
    const saved =
      typeof localStorage !== 'undefined' ? localStorage.getItem('flops_public_language') : null;
    if (saved === 'zh' || saved === 'en') return saved;
  } catch {
    /* ignore storage errors in restricted contexts */
  }
  const navLang =
    typeof navigator !== 'undefined' && typeof navigator.language === 'string'
      ? navigator.language
      : '';
  return /^zh/i.test(navLang) ? 'zh' : 'en';
}

function getAvailableEntries(snapshot) {
  const am = snapshot?.available_models;
  if (am && typeof am === 'object' && !Array.isArray(am)) {
    const entries = Object.entries(am)
      .filter(([, value]) => typeof value === 'string' && value.trim())
      .map(([label, value]) => ({ label: label || value.trim(), value: value.trim() }));
    if (entries.length > 0) return entries;
  }
  const sel = typeof snapshot?.selected_model === 'string' ? snapshot.selected_model.trim() : '';
  if (sel) {
    return [{ label: snapshot?.selected_model_label || sel, value: sel }];
  }
  return [];
}

function getConfiguredChatByokProviders(snapshot) {
  const statusMap = snapshot?.provider_key_status;
  if (!statusMap || typeof statusMap !== 'object' || Array.isArray(statusMap)) return [];
  return Object.entries(statusMap)
    .filter(([key, val]) => {
      if (!key || NON_CHAT_BYOK_PROVIDERS.has(key) || !val) return false;
      if (typeof val === 'object') return val.configured !== false;
      return Boolean(val);
    })
    .map(([key]) => key);
}

function summarizeAvailableSources(entries, hasOfficialSubscription, snapshot) {
  const sourceSet = new Set();
  for (const entry of entries) {
    const pk = getAllowlistProviderKeyFromModelId(entry.value, snapshot);
    if (pk === 'official') {
      if (hasOfficialSubscription) sourceSet.add('official');
    } else if (pk === 'siwc') {
      sourceSet.add('siwc');
    } else if (pk === 'codex') {
      sourceSet.add('codex');
    } else if (pk === 'flops') {
      sourceSet.add('flops');
    } else if (pk && pk !== 'other') {
      sourceSet.add('byok');
    }
  }
  return Array.from(sourceSet);
}

/**
 * Derive honest, non-misleading model readiness state for the empty chat canvas
 * and composer model trigger from real `/api/models/config` data + fetch status.
 *
 * Kinds:
 * - `loading`: authenticated & initial `/api/models/config` still in flight
 * - `error`: authenticated & `/api/models/config` failed with no usable models loaded
 * - `ready`: at least one chat model is available (official subscription, BYOK, SIWC, Codex, or Flops node)
 * - `siwc_needs_reauth`: ChatGPT OAuth was connected, expired, and no other chat models are available
 * - `configured_none_enabled`: user has official subscription, BYOK key, OAuth, or online node, yet 0 models are enabled
 * - `unconfigured`: loaded cleanly with 0 usable models and no configured chat source
 */
export function deriveModelLandingState({
  authenticated = false,
  fetchStatus = 'idle',
  fetchError = '',
  snapshot = null,
} = {}) {
  const availableEntries = getAvailableEntries(snapshot);
  const availableCount = availableEntries.length;

  const officialInfo =
    snapshot?.official_subscription && typeof snapshot.official_subscription === 'object'
      ? snapshot.official_subscription
      : {};
  const hasOfficialSubscription = Boolean(officialInfo.subscribed);
  const officialTierLabel =
    typeof officialInfo.tier_label === 'string' ? officialInfo.tier_label.trim() : '';

  const configuredByokProviders = getConfiguredChatByokProviders(snapshot);
  const catalog = Array.isArray(snapshot?.allowlist_provider_catalog)
    ? snapshot.allowlist_provider_catalog
    : [];
  const configuredByokLabels = configuredByokProviders.map((pk) => providerKeyLabel(catalog, pk));

  const siwcInfo = snapshot?.siwc && typeof snapshot.siwc === 'object' ? snapshot.siwc : {};
  const siwcConnected = Boolean(siwcInfo.connected);
  // Real backend (`siwc_tokens.get_public_status`) sets `connected: false` whenever `needs_reauth: true`.
  const siwcNeedsReauth = Boolean(siwcInfo.needs_reauth);

  const codexConnected = Boolean(snapshot?.codex?.connected);
  const onlineFlopsCount = Array.isArray(snapshot?.flops_online_model_ids)
    ? snapshot.flops_online_model_ids.filter((id) => typeof id === 'string' && id.trim()).length
    : 0;

  const base = {
    availableCount,
    hasOfficialSubscription,
    officialTierLabel,
    configuredByokProviders,
    configuredByokLabels,
    siwcConnected,
    siwcNeedsReauth,
    codexConnected,
    onlineFlopsCount,
    fetchError: typeof fetchError === 'string' ? fetchError : '',
    sources: summarizeAvailableSources(availableEntries, hasOfficialSubscription, snapshot),
  };

  if (!authenticated) {
    return {
      ...base,
      kind: 'ready',
      needsSetup: false,
      primaryAction: null,
    };
  }

  if (availableCount > 0) {
    return {
      ...base,
      kind: 'ready',
      needsSetup: false,
      primaryAction: null,
    };
  }

  if (fetchStatus === 'idle' || fetchStatus === 'loading') {
    return {
      ...base,
      kind: 'loading',
      needsSetup: false,
      primaryAction: null,
    };
  }

  if (fetchStatus === 'error') {
    return {
      ...base,
      kind: 'error',
      needsSetup: false,
      primaryAction: 'retry',
    };
  }

  if (
    siwcNeedsReauth &&
    !hasOfficialSubscription &&
    configuredByokProviders.length === 0 &&
    !codexConnected &&
    onlineFlopsCount === 0
  ) {
    return {
      ...base,
      kind: 'siwc_needs_reauth',
      needsSetup: true,
      primaryAction: 'siwc',
    };
  }

  if (
    hasOfficialSubscription ||
    configuredByokProviders.length > 0 ||
    siwcConnected ||
    codexConnected ||
    onlineFlopsCount > 0
  ) {
    return {
      ...base,
      kind: 'configured_none_enabled',
      needsSetup: true,
      primaryAction: 'models',
    };
  }

  return {
    ...base,
    kind: 'unconfigured',
    needsSetup: true,
    primaryAction: 'add-provider',
  };
}

/**
 * Format a subtle source caption for already-ready users (official subscription, BYOK, etc.).
 */
export function formatReadySourceCaption(state, lang = 'zh') {
  const en = lang === 'en';
  if (!state || state.kind !== 'ready') return '';
  const { sources = [], hasOfficialSubscription, officialTierLabel } = state;
  const hasOfficial = hasOfficialSubscription && sources.includes('official');
  const hasSelfConfigured =
    sources.includes('byok') || sources.includes('siwc') || sources.includes('codex');

  if (hasOfficial && hasSelfConfigured) {
    if (en) {
      return officialTierLabel
        ? `${officialTierLabel} & your providers`
        : 'Official subscription & your providers';
    }
    return officialTierLabel ? `${officialTierLabel} · 自配供应商` : '官方订阅 · 自配供应商';
  }
  if (hasOfficial) {
    if (en) return officialTierLabel || 'Official subscription';
    return officialTierLabel || '官方订阅';
  }
  if (sources.includes('siwc') && !sources.includes('byok')) {
    return en ? 'ChatGPT subscription' : 'ChatGPT 订阅';
  }
  if (sources.includes('codex') && !sources.includes('byok')) {
    return en ? 'Codex subscription' : 'Codex 订阅';
  }
  if (sources.includes('byok')) {
    return en ? 'API Key (BYOK)' : '自有 API Key';
  }
  if (sources.includes('flops')) {
    return en ? 'Flops resource node' : 'Flops 资源节点';
  }
  return '';
}

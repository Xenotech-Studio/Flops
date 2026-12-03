import { getAllowlistProviderKeyFromModelId, marketIdOf } from '../utils/models.js';

const NON_BYOK_PROVIDERS = new Set(['official', 'flops', 'other', 'siwc', 'codex']);

/**
 * Pre-group and index the Settings model allowlist catalog once per
 * `modelConfigForSettings` change so checkbox toggles and section accordions
 * run in O(1) lookup time per rendered model row instead of O(M * S + M * P).
 */
export function buildAllowlistCatalogModel(modelConfig) {
  if (!modelConfig || typeof modelConfig !== 'object') {
    return null;
  }

  const allModels = modelConfig.all_models || {};
  const groups = {};
  for (const [label, mid] of Object.entries(allModels)) {
    const providerKey = getAllowlistProviderKeyFromModelId(mid);
    if (!groups[providerKey]) groups[providerKey] = [];
    groups[providerKey].push([label, mid, marketIdOf(mid)]);
  }

  const catalog = Array.isArray(modelConfig.allowlist_provider_catalog)
    ? modelConfig.allowlist_provider_catalog
    : [];
  const providerLabelsByKey = new Map();
  let orderKeys;
  if (catalog.length > 0) {
    orderKeys = [];
    for (let i = 0; i < catalog.length; i += 1) {
      const entry = catalog[i];
      if (!entry || !entry.key) continue;
      orderKeys.push(entry.key);
      // Match `catalog.find(x => x && x.key === k)` first-match semantics.
      if (!providerLabelsByKey.has(entry.key)) {
        providerLabelsByKey.set(
          entry.key,
          typeof entry.label === 'string' && entry.label ? entry.label : entry.key,
        );
      }
    }
  } else {
    orderKeys = Object.keys(groups).sort();
  }

  const byokProviderKeys = [];
  const byokProviderKeySet = new Set();
  for (let i = 0; i < orderKeys.length; i += 1) {
    const key = orderKeys[i];
    if (!NON_BYOK_PROVIDERS.has(key)) {
      byokProviderKeys.push(key);
      byokProviderKeySet.add(key);
    }
  }

  const siwcInfo = modelConfig.siwc || {};
  const siwcConnected = !!siwcInfo.connected;
  const codexConnected = !!modelConfig.codex?.connected;
  const providerKeyStatus = modelConfig.provider_key_status || {};
  const configuredSet = new Set(Object.keys(providerKeyStatus));

  const shownByokSet = new Set();
  const addableProviders = [];
  for (let i = 0; i < byokProviderKeys.length; i += 1) {
    const key = byokProviderKeys[i];
    if (configuredSet.has(key)) {
      shownByokSet.add(key);
    } else {
      addableProviders.push(key);
    }
  }
  if (!(siwcConnected && (groups.siwc || []).length > 0)) {
    addableProviders.push('siwc');
  }

  const visibleKeys = [];
  for (let i = 0; i < orderKeys.length; i += 1) {
    const pk = orderKeys[i];
    if (
      pk === 'official' ||
      pk === 'flops' ||
      shownByokSet.has(pk) ||
      (pk === 'siwc' && siwcConnected) ||
      (pk === 'codex' && codexConnected)
    ) {
      visibleKeys.push(pk);
    }
  }

  return {
    groups,
    providerLabelsByKey,
    byokProviderKeySet,
    visibleKeys,
    addableProviders,
    siwcInfo,
    siwcConnected,
    codexConnected,
  };
}

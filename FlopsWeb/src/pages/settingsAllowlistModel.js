import { getAllowlistProviderKeyFromModelId, marketIdOf } from '../utils/models.js';

const NON_BYOK_PROVIDERS = new Set(['official', 'flops', 'other', 'siwc', 'codex']);

/** 兼容旧版人读标签（allowlist_provider_labels）的规范化；显式 allowlist_provider_keys 不受 catalog 截断。 */
export function normalizeLegacyAllowlistProviderLabels(arr, catalog) {
  const orderKeys = Array.isArray(catalog) ? catalog.map((e) => e && e.key).filter(Boolean) : [];
  const labelToKey = Object.fromEntries(
    (Array.isArray(catalog) ? catalog : [])
      .filter((e) => e && e.label)
      .map((e) => [String(e.label), e.key]),
  );
  const keySet = new Set(orderKeys);
  const seen = new Set();
  for (const x of Array.isArray(arr) ? arr : []) {
    const s = String(x).trim();
    if (!s) continue;
    let k = null;
    if (keySet.size) {
      if (keySet.has(s)) k = s;
      else if (keySet.has(s.toLowerCase())) k = s.toLowerCase();
      else k = labelToKey[s] || null;
    } else {
      k = s;
    }
    if (k && (!keySet.size || keySet.has(k)) && !seen.has(k)) seen.add(k);
  }
  if (seen.size === 0) {
    return orderKeys.length ? orderKeys.slice() : [];
  }
  return orderKeys.length ? orderKeys.filter((k) => seen.has(k)) : Array.from(seen);
}

/**
 * 解析服务端配置响应中的已启用供应商列表（与 Desktop `providerKeysFromConfigResponse` 完全同口径）：
 * - 当响应显式返回 `allowlist_provider_keys` 数组时，服务端清单为权威；按 `allowlist_provider_catalog` 排序并
 *   保留不在 catalog 中的新供应商 key（绝不静默丢弃），也允许合法空数组。
 * - 旧服务端仅返回 `allowlist_provider_labels` 或缺省时，回退至 legacy 标签规范化。
 */
export function providerKeysFromConfigResponse(res) {
  const cat = res?.allowlist_provider_catalog;
  if (Array.isArray(res?.allowlist_provider_keys)) {
    const keys = [
      ...new Set(
        res.allowlist_provider_keys
          .filter((k) => typeof k === 'string' && k.trim())
          .map((k) => k.trim()),
      ),
    ];
    const order = Array.isArray(cat) ? cat.map((e) => e?.key).filter(Boolean) : [];
    return [...order.filter((k) => keys.includes(k)), ...keys.filter((k) => !order.includes(k))];
  }
  const raw = Array.isArray(res?.allowlist_provider_labels) ? res.allowlist_provider_labels : null;
  if (raw == null) {
    return normalizeLegacyAllowlistProviderLabels([], cat);
  }
  return normalizeLegacyAllowlistProviderLabels(raw, cat);
}

/**
 * 切换某供应商启用开关后的目标供应商列表（保留不在 catalog 中的新供应商 key，避免被过滤丢弃）。
 * 列表为空时返回 null（后端要求至少保留一个供应商）。
 */
export function computeNextProviderAllowlistKeys(prevKeys, providerKey, currentlyChecked, catalog) {
  const prev = Array.isArray(prevKeys) ? prevKeys : [];
  const next = currentlyChecked
    ? prev.filter((p) => p !== providerKey)
    : [...new Set([...prev, providerKey])];
  if (next.length === 0) return null;
  const orderKeys = Array.isArray(catalog) ? catalog.map((e) => e && e.key).filter(Boolean) : [];
  return [...orderKeys.filter((k) => next.includes(k)), ...next.filter((k) => !orderKeys.includes(k))];
}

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
  const hasServerProviderMap = Boolean(
    modelConfig.model_provider_keys &&
      typeof modelConfig.model_provider_keys === 'object' &&
      !Array.isArray(modelConfig.model_provider_keys) &&
      Object.keys(modelConfig.model_provider_keys).length > 0,
  );
  const groups = {};
  for (const [label, mid] of Object.entries(allModels)) {
    const providerKey = getAllowlistProviderKeyFromModelId(mid, modelConfig);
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
    const seenOrderKeys = new Set();
    for (let i = 0; i < catalog.length; i += 1) {
      const entry = catalog[i];
      if (!entry || !entry.key) continue;
      orderKeys.push(entry.key);
      seenOrderKeys.add(entry.key);
      // Match `catalog.find(x => x && x.key === k)` first-match semantics.
      if (!providerLabelsByKey.has(entry.key)) {
        providerLabelsByKey.set(
          entry.key,
          typeof entry.label === 'string' && entry.label ? entry.label : entry.key,
        );
      }
    }
    // 若服务端权威 model_provider_keys 归出 catalog 未列出的供应商，保留其分组不静默隐藏。
    if (hasServerProviderMap) {
      for (const extraKey of Object.keys(groups).sort()) {
        if (!seenOrderKeys.has(extraKey)) {
          orderKeys.push(extraKey);
          seenOrderKeys.add(extraKey);
        }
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

export const OFFICIAL_OWNER = 'flops_official';

/** 模型 id 为 `<owner>:<market_id>`；按「首个冒号且左侧无斜杠」切分 owner（与后端一致）。 */
export function ownerOf(modelId) {
  const s = String(modelId || '').trim();
  if (!s) return '';
  const i = s.indexOf(':');
  if (i > 0 && s.slice(0, i).indexOf('/') === -1) return s.slice(0, i);
  return '';
}

/** 取 market_id 部分（剥 owner）；价格 / thinking / 能力等表均以 market_id 为键。 */
export function marketIdOf(modelId) {
  const s = String(modelId || '').trim();
  if (!s) return '';
  const i = s.indexOf(':');
  if (i > 0 && s.slice(0, i).indexOf('/') === -1) return s.slice(i + 1);
  return s;
}

/**
 * 前端镜像后端 _get_model_vision_capabilities：能力表按 market_id 为键，
 * image_understanding 或 text_reading 任一 supports=true 即视觉模型（看图/认字任一具备即可）。
 * capabilitiesMap 为 /models/config 的 model_capabilities（{ <market_id>: { image_understanding:{supports}, ... } }）。
 * 未测 / 缺条目 → false，与后端「未测即剥图」口径一致。
 */
export function modelSupportsVision(capabilitiesMap, modelId) {
  if (!capabilitiesMap || typeof capabilitiesMap !== 'object') return false;
  const caps = capabilitiesMap[marketIdOf(modelId)];
  if (!caps || typeof caps !== 'object') return false;
  const iu = caps.image_understanding && caps.image_understanding.supports;
  const tr = caps.text_reading && caps.text_reading.supports;
  return Boolean(iu || tr);
}

/**
 * 历史静态兜底前缀表：仅在旧版服务端未下发 `model_provider_keys` 与 `allowlist_provider_catalog`、
 * 或调用方未传入服务端配置上下文时兜底使用；新接入供应商以服务端下发为准，无需修改此表。
 */
const KNOWN_MARKET_PROVIDERS = new Set([
  'openrouter',
  'openai',
  'gemini',
  'anthropic',
  'minimax',
  'dashscope',
  'deepseek',
  'boundlessai',
  'aiprimetech',
  'bailianplan',
  'kimicode',
  'zhipu-coding',
  'zhipu',
  'compshare-coding',
  'compshare',
  'suanli',
  'suanli-guochan',
  'xingchiapi',
  'codex',
  'siwc',
]);

const NON_PREFIX_CATALOG_KEYS = new Set(['official', 'flops', 'other', 'xai']);
const _catalogKeySetCache = new WeakMap();

function isPlainObject(v) {
  return Boolean(v && typeof v === 'object' && !Array.isArray(v));
}

function isModelConfigShape(v) {
  return (
    isPlainObject(v) &&
    ('model_provider_keys' in v ||
      'allowlist_provider_catalog' in v ||
      'all_models' in v ||
      'available_models' in v ||
      'provider_key_status' in v)
  );
}

function extractProviderMap(configOrMap) {
  if (!isPlainObject(configOrMap)) return null;
  if (isModelConfigShape(configOrMap)) {
    return isPlainObject(configOrMap.model_provider_keys) ? configOrMap.model_provider_keys : null;
  }
  return configOrMap;
}

function extractCatalogProviderKeys(configOrMap) {
  const catalog = Array.isArray(configOrMap)
    ? configOrMap
    : isPlainObject(configOrMap) && Array.isArray(configOrMap.allowlist_provider_catalog)
      ? configOrMap.allowlist_provider_catalog
      : null;
  if (!catalog || catalog.length === 0) return null;
  let cached = _catalogKeySetCache.get(catalog);
  if (cached) return cached;
  cached = new Set();
  for (let i = 0; i < catalog.length; i += 1) {
    const entry = catalog[i];
    if (!entry || typeof entry.key !== 'string') continue;
    const key = entry.key.trim();
    if (!key || NON_PREFIX_CATALOG_KEYS.has(key)) continue;
    if (Array.isArray(entry.purposes) && entry.purposes.length > 0) continue;
    cached.add(key);
  }
  _catalogKeySetCache.set(catalog, cached);
  return cached;
}

/**
 * 解析模型的供应商归类 key（优先消费服务端 `/api/models/config` 的权威 `model_provider_keys`）：
 * 1. 服务端 `model_provider_keys[modelId]`（按完整 modelId 键，精确区分 official/BYOK/动态模型及任意未来新供应商）；
 * 2. 旧版服务端缺 `model_provider_keys` 或历史模型不在表内时：先判 `flops/` 与 `flops_official` owner，
 *    再按 market 路由首段对照服务端 `allowlist_provider_catalog`（无需前端发版写死新前缀）；
 * 3. 无服务端上下文时回退静态兜底表 `KNOWN_MARKET_PROVIDERS`，最终落 `other`。
 */
export function getAllowlistProviderKeyFromModelId(modelId, configOrProviderMap = null) {
  if (!modelId || typeof modelId !== 'string') return 'other';
  const trimmed = modelId.trim();
  if (!trimmed) return 'other';

  const providerMap = extractProviderMap(configOrProviderMap);
  if (providerMap) {
    const mapped = Object.prototype.hasOwnProperty.call(providerMap, trimmed)
      ? providerMap[trimmed]
      : Object.prototype.hasOwnProperty.call(providerMap, modelId)
        ? providerMap[modelId]
        : null;
    if (typeof mapped === 'string' && mapped.trim()) {
      return mapped.trim();
    }
  }

  const owner = ownerOf(trimmed);
  const market = marketIdOf(trimmed);
  const slash = market.indexOf('/');
  const prefix = slash > 0 ? market.slice(0, slash) : '';
  if (prefix === 'flops') return 'flops';
  if (owner === OFFICIAL_OWNER) return 'official';
  if (prefix) {
    const catalogKeys = extractCatalogProviderKeys(configOrProviderMap);
    if (catalogKeys && catalogKeys.has(prefix)) return prefix;
    if (KNOWN_MARKET_PROVIDERS.has(prefix)) return prefix;
  }
  return 'other';
}

/** 展示名须用服务端 allowlist_provider_catalog；此处仅在对照 catalog 缺失时退回 key */
export function providerKeyLabel(catalog, providerKey) {
  const k = String(providerKey || '').trim();
  if (!k) return '';
  const e = (catalog || []).find((x) => x && x.key === k);
  return (e && typeof e.label === 'string' && e.label) || k;
}

export function groupModelsByProvider(allModels, configOrProviderMap = null) {
  const groups = {};
  for (const [label, modelId] of Object.entries(allModels || {})) {
    const p = getAllowlistProviderKeyFromModelId(modelId, configOrProviderMap);
    if (!groups[p]) groups[p] = [];
    groups[p].push([label, modelId]);
  }
  return groups;
}

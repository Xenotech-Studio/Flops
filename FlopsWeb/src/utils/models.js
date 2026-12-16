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

const KNOWN_MARKET_PROVIDERS = new Set([
  'openrouter',
  'openai',
  'minimax',
  'dashscope',
  'deepseek',
  'boundlessai',
  'aiprimetech',
  'kimicode',
  'zhipu-coding',
  'zhipu',
  'compshare-coding',
  'compshare',
  'suanli',
  'suanli-guochan',
  'codex',
  'siwc',
]);

/** 与服务器 _get_allowlist_provider_key 一致：资源节点 flops/→flops；官方 owner→official；其余按 market 路由首段。 */
export function getAllowlistProviderKeyFromModelId(modelId) {
  if (!modelId || typeof modelId !== 'string') return 'other';
  const owner = ownerOf(modelId);
  const market = marketIdOf(modelId);
  const slash = market.indexOf('/');
  const prefix = slash > 0 ? market.slice(0, slash) : '';
  if (prefix === 'flops') return 'flops';
  if (owner === OFFICIAL_OWNER) return 'official';
  if (prefix && KNOWN_MARKET_PROVIDERS.has(prefix)) return prefix;
  return 'other';
}

/** 展示名须用服务端 allowlist_provider_catalog；此处仅在对照 catalog 缺失时退回 key */
export function providerKeyLabel(catalog, providerKey) {
  const k = String(providerKey || '').trim();
  if (!k) return '';
  const e = (catalog || []).find((x) => x && x.key === k);
  return (e && typeof e.label === 'string' && e.label) || k;
}

export function groupModelsByProvider(allModels) {
  const groups = {};
  for (const [label, modelId] of Object.entries(allModels || {})) {
    const p = getAllowlistProviderKeyFromModelId(modelId);
    if (!groups[p]) groups[p] = [];
    groups[p].push([label, modelId]);
  }
  return groups;
}

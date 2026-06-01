/** 与服务器 _get_allowlist_provider_key、model_id 路由首段一致（算法非展示字典） */
export function getAllowlistProviderKeyFromModelId(modelId) {
  if (!modelId || typeof modelId !== 'string') return 'other';
  const id = String(modelId).trim();
  if (id.startsWith('openrouter/')) return 'openrouter';
  if (id.startsWith('flops/')) return 'flops';
  if (id.startsWith('minimax/')) return 'minimax';
  if (id.startsWith('dashscope/')) return 'dashscope';
  if (id.startsWith('deepseek/')) return 'deepseek';
  if (id.startsWith('boundlessai/')) return 'boundlessai';
  if (id.startsWith('aiprimetech/')) return 'aiprimetech';
  if (id.startsWith('bailianplan/')) return 'bailianplan';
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

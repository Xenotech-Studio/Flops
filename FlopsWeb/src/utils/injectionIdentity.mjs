/** Durable input identity survives encryption, multimodal content and replay. */
export function injectionKeys(value) {
  const keys = [];
  const client = value?.client_msg_id || value?.metadata?.client_msg_id || value?.id;
  const message = value?._msg_id;
  if (client) keys.push(`input:${client}`);
  if (message) keys.push(`message:${message}`);
  return keys;
}

export function sameInjection(a, b) {
  const keys = new Set(injectionKeys(a));
  return injectionKeys(b).some(key => keys.has(key));
}

export function injectionText(value) {
  const content = value?.content ?? value?.text;
  const text = typeof content === 'string' ? content : Array.isArray(content)
    ? content.filter(p => p?.type === 'text' && typeof p.text === 'string').map(p => p.text).join('') : '';
  if (text.trim()) return text;
  if (Array.isArray(content) && content.some(p => p?.type === 'image_url' || p?.type === 'image')) return '图片消息';
  if (value?.metadata?.flops_attachments?.length) return '附件消息';
  if (value?.metadata?.flops_refs?.length) return '引用消息';
  if (value?.content_ciphertext || value?.decrypt_error || value?.metadata?.decrypt_error) return '消息暂时无法解密，请解锁会话后重试';
  return '';
}

export function injectionBlock(value) {
  return { ...value, type: 'user_injection', arrival: 'injection',
    client_msg_id: value?.client_msg_id || value?.metadata?.client_msg_id || value?.id,
    _msg_id: value?._msg_id };
}

export function upsertInjection(blocks, value) {
  const block = injectionBlock(value);
  if (!injectionText(block)) return blocks;
  const index = blocks.findIndex(b => b?.type === 'user_injection' && sameInjection(b, block));
  if (index < 0) return [...blocks, block];
  return blocks.map((b, i) => i === index ? { ...b, ...block } : b);
}

export function injectionBlocks(messages) {
  return messages.flatMap(m => Array.isArray(m?.blocks) ? m.blocks.filter(b => b?.type === 'user_injection') : []);
}

export function reconcileInjections(pending, blocks) {
  const next = pending.filter(item => !blocks.some(block => injectionText(block) && sameInjection(item, block)));
  return next.length === pending.length ? pending : next;
}


export function withoutPersistedInjections(blocks, messages) {
  const persisted = injectionBlocks(messages);
  const next = blocks.filter(block => block?.type !== 'user_injection' ||
    !persisted.some(saved => injectionText(saved) && sameInjection(block, saved)));
  return next.length === blocks.length ? blocks : next;
}

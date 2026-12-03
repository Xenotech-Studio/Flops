function injectionClientId(value) {
  return value?.client_msg_id || value?.metadata?.client_msg_id || value?.id;
}

function addInjectionKeys(target, value) {
  const client = injectionClientId(value);
  const message = value?._msg_id;
  if (client) target.add(`input:${client}`);
  if (message) target.add(`message:${message}`);
}

function hasAnyInjectionKey(value, keySet) {
  const client = injectionClientId(value);
  if (client && keySet.has(`input:${client}`)) return true;
  const message = value?._msg_id;
  if (message && keySet.has(`message:${message}`)) return true;
  return false;
}

/** Durable input identity survives encryption, multimodal content and replay. */
export function injectionKeys(value) {
  const keys = [];
  const client = injectionClientId(value);
  const message = value?._msg_id;
  if (client) keys.push(`input:${client}`);
  if (message) keys.push(`message:${message}`);
  return keys;
}

export function sameInjection(a, b) {
  const clientA = injectionClientId(a);
  if (clientA) {
    const clientB = injectionClientId(b);
    if (clientB && String(clientA) === String(clientB)) return true;
  }
  const msgA = a?._msg_id;
  if (msgA) {
    const msgB = b?._msg_id;
    if (msgB && String(msgA) === String(msgB)) return true;
  }
  return false;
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
  const out = [];
  for (let i = 0; i < messages.length; i++) {
    const blocks = messages[i]?.blocks;
    if (!Array.isArray(blocks)) continue;
    for (let j = 0; j < blocks.length; j++) {
      const b = blocks[j];
      if (b?.type === 'user_injection') out.push(b);
    }
  }
  return out;
}

export function reconcileInjections(pending, blocks) {
  if (!pending.length || !blocks.length) return pending;
  const activeKeys = new Set();
  for (let i = 0; i < blocks.length; i++) {
    const block = blocks[i];
    if (injectionText(block)) addInjectionKeys(activeKeys, block);
  }
  if (activeKeys.size === 0) return pending;
  const next = pending.filter(item => !hasAnyInjectionKey(item, activeKeys));
  return next.length === pending.length ? pending : next;
}


export function withoutPersistedInjections(blocks, messages) {
  if (!blocks.length) return blocks;
  let hasUserInjection = false;
  for (let i = 0; i < blocks.length; i++) {
    if (blocks[i]?.type === 'user_injection') {
      hasUserInjection = true;
      break;
    }
  }
  if (!hasUserInjection) return blocks;
  const persistedKeys = new Set();
  for (let i = 0; i < messages.length; i++) {
    const msgBlocks = messages[i]?.blocks;
    if (!Array.isArray(msgBlocks)) continue;
    for (let j = 0; j < msgBlocks.length; j++) {
      const saved = msgBlocks[j];
      if (saved?.type === 'user_injection' && injectionText(saved)) {
        addInjectionKeys(persistedKeys, saved);
      }
    }
  }
  if (persistedKeys.size === 0) return blocks;
  const next = blocks.filter(
    block => block?.type !== 'user_injection' || !hasAnyInjectionKey(block, persistedKeys),
  );
  return next.length === blocks.length ? blocks : next;
}

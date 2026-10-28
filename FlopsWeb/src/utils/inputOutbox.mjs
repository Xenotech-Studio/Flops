/** A durable record per logical message; hydration cannot erase unacknowledged input.
 * The codec must encrypt when the conversation is encrypted. Never store wire keys.
 */
export function createInputOutbox(storage, codec) {
  const prefix = 'flops-input-v2:';
  const key = (scope, id) => `${prefix}${encodeURIComponent(scope)}:${id}`;
  return {
    put(scope, payload, id = crypto.randomUUID()) {
      const existing = storage.getItem(key(scope, id));
      if (existing) return codec.decode(existing);
      const record = { id, payload: structuredClone(payload), createdAt: Date.now() };
      storage.setItem(key(scope, id), codec.encode(record));
      return record;
    },
    list(scope) {
      const start = `${prefix}${encodeURIComponent(scope)}:`;
      const records = [];
      for (let i = 0; i < storage.length; i++) {
        const name = storage.key(i);
        if (name?.startsWith(start)) records.push(codec.decode(storage.getItem(name)));
      }
      return records.sort((a, b) => a.createdAt - b.createdAt);
    },
    acknowledge(scope, id, response) {
      if (response?.protocol !== 2 || response?.receipt?.client_msg_id !== id) {
        throw new Error('服务端尚未确认持久接收；消息已保留，请升级服务端后重试');
      }
      storage.removeItem(key(scope, id));
    },
    discard(scope, id) { storage.removeItem(key(scope, id)); },
  };
}

export function mergePendingInputs(remote, local) {
  const ids = new Set(remote.map(item => item.id));
  return [...remote, ...local.filter(item => !ids.has(item.id))];
}

/** Merge server delivery by logical identity, never by text shared by two devices. */
export function mergeDeliveredInput(messages, delivered) {
  const id = delivered.metadata?.client_msg_id;
  const index = id ? messages.findIndex(message => message.role === 'user' && message.metadata?.client_msg_id === id) : -1;
  if (index < 0) return [...messages, delivered];
  return messages.map((message, at) => at === index ? { ...message, ...delivered } : message);
}

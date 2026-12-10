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
  if (value?.metadata?.flops_attachments?.length || Array.isArray(content) && content.some(p => p?.type === 'flops_attachment')) return '附件消息';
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
    const message = messages[i];
    if (message?.role === 'user' && message.arrival === 'injection') out.push(message);
    const blocks = message?.blocks;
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


function addTaskEventKeys(target, value) {
  if (!value || typeof value !== 'object') return;
  const ev = value.task_event && typeof value.task_event === 'object' ? value.task_event : value;
  const msgId = typeof value._msg_id === 'string' && value._msg_id.trim() ? value._msg_id.trim() : '';
  if (msgId) target.add(`te-msg:${msgId}`);
  const notifId = typeof ev.notification_id === 'string' && ev.notification_id.trim() ? ev.notification_id.trim() : '';
  if (notifId) {
    target.add(`te-notif:${notifId}`);
    target.add(`te-msg:task-event-${notifId}`);
  }
  const kind = typeof ev.kind === 'string' ? ev.kind.trim() : '';
  if (kind === 'external_wait') {
    const waitId = typeof ev.wait_id === 'string' && ev.wait_id.trim() ? ev.wait_id.trim() : '';
    const phase = typeof ev.phase === 'string' && ev.phase.trim() ? ev.phase.trim() : '';
    if (waitId && phase) {
      target.add(`te-xwait:${waitId}:${phase}`);
      target.add(`te-notif:xwait:${waitId}:${phase}`);
      target.add(`te-msg:task-event-xwait:${waitId}:${phase}`);
    }
  } else if (!msgId && !notifId) {
    const taskId = typeof ev.task_id === 'string' && ev.task_id.trim() ? ev.task_id.trim() : '';
    const phase = typeof ev.phase === 'string' && ev.phase.trim() ? ev.phase.trim() : '';
    if (taskId) target.add(`te-task:${kind}:${taskId}:${phase}`);
  }
}

export function taskEventKeys(value) {
  const keys = new Set();
  addTaskEventKeys(keys, value);
  return [...keys];
}

export function sameTaskEvent(a, b) {
  const keysA = new Set();
  addTaskEventKeys(keysA, a);
  if (keysA.size === 0) return false;
  const keysB = new Set();
  addTaskEventKeys(keysB, b);
  for (const key of keysB) {
    if (keysA.has(key)) return true;
  }
  return false;
}

function mergeTaskEventObject(prevEv, nextEv) {
  if (!prevEv || typeof prevEv !== 'object') return nextEv;
  if (!nextEv || typeof nextEv !== 'object') return prevEv;
  if (!nextEv.core_projection && prevEv.core_projection) {
    return { ...nextEv, core_projection: prevEv.core_projection };
  }
  return nextEv;
}

export function upsertTaskEventBlock(blocks, eventPayload) {
  if (!eventPayload || !eventPayload.task_event) return blocks;
  const stableId =
    eventPayload._msg_id ||
    (eventPayload.task_event?.notification_id
      ? `task-event-${eventPayload.task_event.notification_id}`
      : null);
  const nextBlock = {
    _msg_id: stableId,
    type: 'task_event',
    task_event: eventPayload.task_event,
    content: eventPayload.content,
    arrival: eventPayload.arrival || 'injection',
  };
  const existingIdx = blocks.findIndex(b => b?.type === 'task_event' && sameTaskEvent(b, nextBlock));
  if (existingIdx < 0) return [...blocks, nextBlock];
  return blocks.map((b, idx) =>
    idx === existingIdx
      ? {
          ...b,
          ...nextBlock,
          _msg_id: nextBlock._msg_id || b._msg_id || null,
          task_event: mergeTaskEventObject(b.task_event, nextBlock.task_event),
        }
      : b,
  );
}

export function upsertTriggerTaskEventMessage(messages, eventPayload) {
  if (!eventPayload || !eventPayload.task_event) return messages;
  const stableId =
    eventPayload._msg_id ||
    (eventPayload.task_event?.notification_id
      ? `task-event-${eventPayload.task_event.notification_id}`
      : null);
  const localCard = {
    _msg_id: stableId,
    role: 'task_event',
    content: typeof eventPayload.content === 'string' ? eventPayload.content : '',
    task_event: eventPayload.task_event,
    arrival: 'trigger',
  };
  if (!Array.isArray(messages)) return [localCard];
  const idx = messages.findIndex(m => m?.role === 'task_event' && sameTaskEvent(m, localCard));
  if (idx >= 0) {
    return messages.map((m, i) =>
      i === idx
        ? {
            ...m,
            ...localCard,
            _msg_id: localCard._msg_id || m._msg_id || null,
            task_event: mergeTaskEventObject(m.task_event, localCard.task_event),
          }
        : m,
    );
  }
  return [...messages, localCard];
}

export function withoutPersistedInjections(blocks, messages) {
  if (!Array.isArray(blocks) || !blocks.length) return blocks;
  let hasUserInjection = false;
  let hasTaskEvent = false;
  for (let i = 0; i < blocks.length; i++) {
    const t = blocks[i]?.type;
    if (t === 'user_injection') hasUserInjection = true;
    else if (t === 'task_event') hasTaskEvent = true;
  }
  if (!hasUserInjection && !hasTaskEvent) return blocks;
  const persistedKeys = new Set();
  const persistedTaskKeys = new Set();
  for (let i = 0; i < messages.length; i++) {
    const msg = messages[i];
    if (!msg || typeof msg !== 'object') continue;
    if (hasTaskEvent && msg.role === 'task_event') {
      addTaskEventKeys(persistedTaskKeys, msg);
    }
    if (hasUserInjection && msg.role === 'user' && msg.arrival === 'injection') {
      addInjectionKeys(persistedKeys, msg);
    }
    const msgBlocks = msg.blocks;
    if (!Array.isArray(msgBlocks)) continue;
    for (let j = 0; j < msgBlocks.length; j++) {
      const saved = msgBlocks[j];
      if (hasUserInjection && saved?.type === 'user_injection' && injectionText(saved)) {
        addInjectionKeys(persistedKeys, saved);
      } else if (hasTaskEvent && saved?.type === 'task_event') {
        addTaskEventKeys(persistedTaskKeys, saved);
      }
    }
  }
  if (persistedKeys.size === 0 && persistedTaskKeys.size === 0) return blocks;
  const next = blocks.filter((block) => {
    if (block?.type === 'user_injection') {
      return !hasAnyInjectionKey(block, persistedKeys);
    }
    if (block?.type === 'task_event' && persistedTaskKeys.size > 0) {
      return !taskEventKeys(block).some(k => persistedTaskKeys.has(k));
    }
    return true;
  });
  return next.length === blocks.length ? blocks : next;
}

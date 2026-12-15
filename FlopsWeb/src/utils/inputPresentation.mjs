function inputAttachments(content) {
  return Array.isArray(content) ? content.flatMap(part =>
    part.type === 'flops_attachment' ? [{ url: part.url, filename: part.filename, mime_type: part.mime_type }]
      : part.type === 'image_url' ? [{ url: part.image_url.url }] : []) : [];
}

/** Durable storage and visual placement are separate. One logical ID has one owner. */
export function isDirectInput(item) {
  return item.direct_input === true || item.metadata?.supersede_suspension === true;
}

export function startInputPresentation({ id, content, refs = [], conversationId, direct,
  thinkingStrength, speedPreference, historyLength, clearComposer, publish }) {
  const metadata = { client_msg_id: id, flops_refs: structuredClone(refs) };
  metadata.flops_attachments = inputAttachments(content);
  const snapshot = { id, content: structuredClone(content), metadata, refs: metadata.flops_refs,
    conversation_id: conversationId || '', direct_input: direct, pending: true,
    local_pending: false, thinking_strength: thinkingStrength,
    ...(speedPreference && speedPreference !== 'standard' ? { speed_preference: speedPreference } : {}),
    history_length: historyLength };
  // Both callbacks run synchronously before any network/IPC wait. Preserve the
  // complete immutable payload before clearing attachment/reference widgets.
  clearComposer();
  publish(snapshot);
  return snapshot;
}

export function reconcilePendingPresentation(incoming, current) {
  const ids = new Set(incoming.map(item => item.id));
  return [...incoming, ...current.filter(item => (item.pending || item.local_pending) && !ids.has(item.id))];
}

export function projectInputPresentation(messages, queue, local, conversationId) {
  const canonicalIds = new Set(messages.map(message => message.metadata?.client_msg_id).filter(Boolean));
  const direct = new Map();
  for (const item of [...queue, ...local.filter(item => item.conversation_id === (conversationId || ''))]) {
    if (isDirectInput(item) && !canonicalIds.has(item.id)) direct.set(item.id, item);
  }
  const directIds = new Set(direct.keys());
  // A completed assistant may arrive before canonical user hydration. Keep the
  // optimistic input at its original boundary instead of moving it after that reply.
  const boundary = item => Number.isInteger(item.history_length)
    ? Math.max(0, Math.min(item.history_length, messages.length)) : messages.length;
  const projected = [...messages];
  [...direct.values()].sort((a, b) => boundary(a) - boundary(b)).forEach((item, offset) => {
    projected.splice(boundary(item) + offset, 0, { role: 'user', content: item.content,
      metadata: { flops_attachments: inputAttachments(item.content), ...item.metadata, client_msg_id: item.id } });
  });
  return {
    messages: projected,
    queue: queue.filter(item => !isDirectInput(item) && !directIds.has(item.id) && !canonicalIds.has(item.id)),
    retries: [...direct.values()].filter(item => item.local_pending && !item.pending),
  };
}

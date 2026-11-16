import { aesGcmDecrypt, base64ToBytes } from '../flops-chat-ui/crypto/index.js';

// Upstream-hosted tools are display blocks, never local tool_calls or executor commands.
export function mergeProviderActivity(blocks, event, scope = '') {
  if (!event || !['hosted_tool', 'citations'].includes(event.event)) return blocks;
  const id = `${scope}:${event.event}:${event.id || event.item_id || 'source'}`;
  const index = blocks.findIndex(b => b.type === 'provider_activity' && b.provider_key === id);
  const activity = { ...(index >= 0 ? blocks[index].activity : {}), ...event,
    provider_type: event.provider_type || (event.type !== 'provider_activity' ? event.type : undefined) || blocks[index]?.activity?.provider_type };
  const next = { type: 'provider_activity', provider_key: id, activity };
  return index < 0 ? [...blocks, next] : blocks.map((b, i) => i === index ? next : b);
}

export function decryptProviderDisplay(message, key) {
  const ciphertext = message?.metadata?.responses_display_ciphertext;
  if (!ciphertext) return message;
  const metadata = { ...message.metadata };
  delete metadata.responses_display;
  try {
    if (!key) throw new Error('key required');
    const value = JSON.parse(new TextDecoder().decode(aesGcmDecrypt(base64ToBytes(ciphertext), key)));
    if (!Array.isArray(value)) throw new Error('invalid display');
    metadata.responses_display = value;
    delete metadata.responses_display_ciphertext;
  } catch {
    metadata.responses_display_decryption_error = true;
  }
  // responses_history is intentionally opaque: never decrypt or display native reasoning.
  return { ...message, metadata };
}

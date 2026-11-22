import { resolveKConvForConversation } from '../flops-chat-ui/crypto/access.js';
import { wrapKConvForWire } from '../flops-chat-ui/crypto/conv.js';

const retryable = new Set(['active_work', 'concurrent_change']);

export async function migrateLegacySummaries({
  list, submit, fetchConvMeta, getKUserBytes, getTransportPubkey, apply,
  stillCurrent = () => true,
  pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
}) {
  let transportPubkey;
  const sessions = await list();
  const results = new Map();
  let pending = sessions;
  for (let pass = 0; pass < 3 && pending.length; pass += 1) {
    const retry = [];
    for (const session of pending) {
      if (!stillCurrent()) return results;
      const id = session.conversation_id;
      let result;
      try {
        const body = { accept_unverified_archive: true, apply };
        if (apply) body.expected_summary_id = session.summary_id;
        if (session.encrypted) {
          if (!getKUserBytes()) {
            results.set(id, { status: 'client_unlock_required' });
            continue;
          }
          const key = await resolveKConvForConversation(id, { fetchConvMeta, getKUserBytes });
          if (!key) {
            results.set(id, { status: 'client_unlock_required' });
            continue;
          }
          transportPubkey ??= await getTransportPubkey();
          body.k_conv_wire = wrapKConvForWire(key, transportPubkey);
        }
        if (!stillCurrent()) return results;
        result = await submit(id, body);
      } catch {
        result = { status: 'request_failed' };
      }
      results.set(id, result);
      if (retryable.has(result.status)) retry.push(session);
    }
    pending = retry;
    if (pending.length && pass < 2) await pause(1500 * (pass + 1));
  }
  return results;
}

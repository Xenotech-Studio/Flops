import { conversationRefNavigationKey, prepareConversationRefCredentials } from '../flops-chat-ui/conversationReferences.js';
import { resolveKConvForConversation } from '../flops-chat-ui/crypto/access.js';
import { decryptIncomingConvIfNeeded } from '../flops-chat-ui/crypto/incoming.js';
import { setCachedKConv, wrapKConvForWire } from '../flops-chat-ui/crypto/conv.js';
import { aesGcmDecrypt, base64ToBytes } from '../flops-chat-ui/crypto/aes.js';

export function createConversationRefsApi({ getAuthHeaders, getKUserBytes, getTransportPubkey, getCurrentId, isNewEncrypted, open }) {
  const request = async (path, body) => {
    const res = await fetch(`/api/conversations${path}`, {
      method: body ? 'POST' : 'GET',
      headers: { ...getAuthHeaders(), ...(body ? { 'Content-Type': 'application/json' } : {}) },
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail?.message || data.detail || '对话已删除或不可访问');
    return data;
  };
  const fetchMeta = id => request(`/${encodeURIComponent(id)}/meta`);
  const resolveKey = id => resolveKConvForConversation(id, { fetchConvMeta: fetchMeta, getKUserBytes });
  const wrapKey = async key => wrapKConvForWire(key, await getTransportPubkey());
  return {
    open,
    async loadClaudeTaskReceipt(deviceId, taskId) {
      const res = await fetch(
        `/api/local_executor/${encodeURIComponent(deviceId)}/bg_tasks/${encodeURIComponent(taskId)}?tail_bytes=-1`,
        { headers: getAuthHeaders(), cache: 'no-store' },
      );
      if (!res.ok) throw new Error('无法读取 Claude 回执');
      return (await res.json()).receipt;
    },
    loadSubagentMetadata(query) {
      if (!query.conversation_id) return Promise.resolve({ title_status: 'unavailable' });
      // A distinct HTTP projection makes old servers fail closed (404), never read history.
      return request(`/${encodeURIComponent(query.conversation_id)}/executor_subagent_metadata`, query);
    },
    async load(id) {
      // Reference preparation must not download/decrypt the conversation's message history.
      const raw = await fetchMeta(id);
      if (raw.encrypted && !(await resolveKey(id))) throw new Error('对话已锁定，请解锁后再引用');
      const result = await decryptIncomingConvIfNeeded({ ...raw, messages: [] }, { getKUserBytes, getParentConvData: fetchMeta });
      return { ...result.conv, id, locked_reason: result.lockedReason };
    },
    async currentEncrypted() {
      const id = getCurrentId();
      return id ? Boolean((await fetchMeta(id)).encrypted) : Boolean(isNewEncrypted());
    },
    prepare(refs, currentId) {
      return prepareConversationRefCredentials(refs, { currentId, fetchMeta, resolveKey, wrapKey });
    },
    async resolve(ref) {
      const id = getCurrentId();
      const key = await resolveKey(id);
      if (!key && (await fetchMeta(id)).encrypted) return { success: false, status: 'credential_required' };
      const result = await request(`/${encodeURIComponent(id)}/refs/resolve`, { ref, ...(key ? { k_conv_wire: await wrapKey(key) } : {}) });
      if (result.success && result.encrypted && key) {
        const targetId = ref.source.conversation_id;
        const targetKey = targetId === id ? key : conversationRefNavigationKey(await fetchMeta(id), key, targetId, {
          decryptJson: (ciphertext, currentKey) => JSON.parse(new TextDecoder().decode(aesGcmDecrypt(base64ToBytes(ciphertext), currentKey))),
          decodeKey: base64ToBytes,
        });
        if (targetKey) setCachedKConv(targetId, targetKey);
        else if (!(await resolveKey(targetId))) return { success: false, status: 'credential_required' };
      }
      return result;
    },
  };
}

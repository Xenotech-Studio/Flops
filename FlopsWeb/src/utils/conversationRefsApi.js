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
    async list() {
      const data = await request('');
      const rows = Array.isArray(data) ? data : data.conversations || [];
      return Promise.all(rows.map(async row => {
        const view = await decryptIncomingConvIfNeeded({ ...row, messages: [] }, { getKUserBytes });
        return { ...row, title: view.conv.title, locked_reason: view.lockedReason };
      }));
    },
    async load(id) {
      const raw = await request(`/${encodeURIComponent(id)}?mark_read=false`);
      if (raw.encrypted && !(await resolveKey(id))) throw new Error('对话已锁定，请解锁后再引用');
      const result = await decryptIncomingConvIfNeeded(raw, { getKUserBytes, getParentConvData: fetchMeta });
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

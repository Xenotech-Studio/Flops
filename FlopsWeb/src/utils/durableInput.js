import { getCachedKConv, aesGcmEncrypt, base64ToBytes, bytesToBase64 } from '../flops-chat-ui';
import { aesGcmDecrypt } from '../userSystem';
import { createInputOutbox } from './inputOutbox.mjs';

export function inputOutboxFor(cid, encrypted) {
  const key = getCachedKConv(cid);
  if (encrypted && !key) throw new Error('缺少会话密钥，发送内容尚未提交，请先解锁会话');
  return createInputOutbox(localStorage, {
    encode(record) {
      const text = JSON.stringify(record);
      return key ? JSON.stringify({ ciphertext: bytesToBase64(aesGcmEncrypt(new TextEncoder().encode(text), key)) }) : text;
    },
    decode(text) {
      const record = JSON.parse(text);
      if (!record.ciphertext) return record;
      if (!key) throw new Error('待发消息正在等待会话密钥');
      return JSON.parse(new TextDecoder().decode(aesGcmDecrypt(base64ToBytes(record.ciphertext), key)));
    },
  });
}

export function retainInput(apiBase, cid, payload, encrypted) {
  // Execution credentials are recreated per attempt, never stored in an outbox.
  const { k_conv_wire: _kc, k_agent_wire: _ka, flops_ref_credentials: _refs, ...content } = payload;
  const id = content.client_msg_id || crypto.randomUUID();
  const scope = `${apiBase}:${cid}`;
  const outbox = inputOutboxFor(cid, encrypted);
  outbox.put(scope, { ...content, client_msg_id: id }, id);
  return { id, scope, outbox };
}

export async function requireDurableProtocol(apiBase, cid, headers, signal) {
  const response = await fetch(`${apiBase}/conversations/${cid}/send_queue`, { headers, signal });
  if (!response.ok || (await response.json()).protocol !== 2) {
    throw new Error('服务端尚未支持可靠投递，消息已保留；请升级服务端后重试');
  }
}

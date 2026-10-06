import test, { afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { constants, generateKeyPairSync, privateDecrypt } from 'node:crypto';
import { createConversationRefsApi } from '../src/utils/conversationRefsApi.js';
import { buildConversationRef } from '../src/flops-chat-ui/conversationReferences.js';
import { getCachedKConv, setCachedKConv, clearCachedKConv } from '../src/flops-chat-ui/crypto/conv.js';
import { aesGcmEncrypt, bytesToBase64 } from '../src/flops-chat-ui/crypto/aes.js';

const originalFetch = globalThis.fetch;
const rsa = generateKeyPairSync('rsa', { modulusLength: 2048 });
const pub = rsa.publicKey.export({ type: 'spki', format: 'pem' }).toString();
const current = new Uint8Array(32).fill(1), target = new Uint8Array(32).fill(2);
const api = () => createConversationRefsApi({ getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }),
  getKUserBytes: () => null, getTransportPubkey: async () => pub, getCurrentId: () => 'current', isNewEncrypted: () => false, open() {} });
const ref = buildConversationRef({ id: 'target', encrypted: true }, { message_role: 'assistant', run_id: 'original' });
const decode = wire => privateDecrypt({ key: rsa.privateKey, padding: constants.RSA_PKCS1_OAEP_PADDING, oaepHash: 'sha256' }, Buffer.from(wire, 'base64'));
afterEach(() => { globalThis.fetch = originalFetch; clearCachedKConv(); });

test('Web sidecar uses real transport wrapping and credentials never enter reference records', async () => {
  setCachedKConv('current', current); setCachedKConv('target', target);
  globalThis.fetch = async () => ({ ok: true, json: async () => ({ encrypted: true }) });
  const payload = await api().prepare([ref, ref], 'current');
  assert.equal(payload.flops_ref_credentials.length, 1);
  assert.deepEqual(decode(payload.k_conv_wire), Buffer.from(current));
  assert.deepEqual(decode(payload.flops_ref_credentials[0].target_k_conv_wire), Buffer.from(target));
  assert.doesNotMatch(JSON.stringify(ref), /wire|credentials/);
});

test('picker loads current state without marking the target read, with real local decryption', async () => {
  setCachedKConv('target', target);
  const ciphertext = bytesToBase64(aesGcmEncrypt(new TextEncoder().encode(JSON.stringify('edited reply')), target));
  let url;
  globalThis.fetch = async requested => { url = requested; return { ok: true, json: async () => ({ id: 'target', encrypted: true, messages: [{ role: 'assistant', run_id: 'original', content_ciphertext: ciphertext }] }) }; };
  const conv = await api().load('target');
  assert.equal(url, '/api/conversations/target?mark_read=false');
  assert.equal(conv.messages[0].content, 'edited reply');
  assert.equal(conv.messages[0].run_id, 'original');
});

test('read checks exact reference and returns replacement state without supplying new grants', async () => {
  setCachedKConv('current', current);
  let captured;
  globalThis.fetch = async (url, init) => {
    captured = { url, body: JSON.parse(init.body) };
    return { ok: true, json: async () => ({ success: false, status: 'work_replaced' }) };
  };
  assert.equal((await api().resolve(ref)).status, 'work_replaced');
  assert.equal(captured.url, '/api/conversations/current/refs/resolve');
  assert.equal(captured.body.ref.source.run_id, 'original');
  assert.equal(captured.body.flops_ref_credentials, undefined);
  assert.deepEqual(decode(captured.body.k_conv_wire), Buffer.from(current));
});

test('plaintext current and unavailable targets are rejected, locked current is rendered as locked', async () => {
  globalThis.fetch = async url => ({ ok: true, json: async () => ({ encrypted: !String(url).includes('/current/') }) });
  await assert.rejects(api().prepare([ref], 'current'), /请新建或切换到加密对话/);
  globalThis.fetch = async () => ({ ok: false, json: async () => ({ detail: '对话已删除或不可访问' }) });
  await assert.rejects(api().prepare([ref], 'current'), /对话已删除/);
  globalThis.fetch = async () => ({ ok: true, json: async () => ({ encrypted: true }) });
  assert.equal((await api().resolve(ref)).status, 'credential_required');
});

test('a persisted read grant restores the local navigation key after cache loss', async () => {
  setCachedKConv('current', current);
  const grant = bytesToBase64(aesGcmEncrypt(new TextEncoder().encode(JSON.stringify({ target: bytesToBase64(target) })), current));
  globalThis.fetch = async url => ({ ok: true, json: async () => String(url).endsWith('/refs/resolve')
    ? { success: true, encrypted: true, status: 'available' }
    : { encrypted: true, authorized_conversations_ciphertext: grant, authorized_conversation_scopes: { target: ['read'] } } });
  assert.equal((await api().resolve(ref)).success, true);
  assert.deepEqual(getCachedKConv('target'), target);
});

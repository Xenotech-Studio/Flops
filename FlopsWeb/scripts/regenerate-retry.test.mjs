import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import vm from 'node:vm';
import test from 'node:test';
import { createRegenerateRequest, regenerateRequestBody } from '../src/utils/regenerateRequest.mjs';

const require = createRequire(import.meta.url);
const { parse } = require('@babel/parser');
const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const web = existsSync(resolve(root, 'src/pages/Chat.jsx'));
const source = readFileSync(resolve(root, web ? 'src/pages/Chat.jsx' : 'src/components/ChatConversationPanel.jsx'), 'utf8');
const ast = parse(source, { sourceType: 'module', plugins: ['jsx'] });
let handler, confirm;
function walk(node) {
  if (!node || typeof node !== 'object') return;
  if (node.type === 'VariableDeclarator' && node.id?.name === 'handleRegenerate') handler = node.init;
  if (node.type === 'FunctionDeclaration' && node.id?.name === 'handleRegenerate') handler = node;
  if (node.type === 'JSXOpeningElement' && node.name?.name === 'RegenerateConfirmModal') {
    confirm = node.attributes.find(a => a.name?.name === 'onConfirm').value.expression;
  }
  for (const value of Object.values(node)) {
    if (Array.isArray(value)) value.forEach(walk);
    else if (value && typeof value === 'object') walk(value);
  }
}
walk(ast);
assert.ok(handler && confirm);

function environment(task, failReload = false) {
  const sent = [], errors = [];
  const noop = () => {};
  const scope = {
    structuredClone, AbortController, TextDecoder, console: { error: (...v) => errors.push(v), warn: noop },
    regenerateRequestBody, conversationId: 'test-conv', panelId: 'test-conv',
    conversationIdRef: { current: 'test-conv' }, conversation: {},
    coreApi: { runtimeBaseUrl: '/test-api' }, API_BASE: '/test-api',
    loading: false, streaming: false, messageWindowMeta: { userCountBefore: 280 },
    messages: task ? [{ role: 'task_event', task_event: { task_id: 'test-task' } }] : [{ role: 'user', content: 'old' }],
    agentSwitchBusyRef: { current: false }, manualStopRef: { current: true },
    outboundStreamAbortRef: { current: null }, currentStreamAbortRef: { current: null },
    currentStreamSessionRef: { current: null },
    getCachedKConv: () => null, getAuthHeaders: () => ({}),
    conversationRefsApi: { prepare: async () => ({}) },
    flopsRefsUnavailable: () => false, withTimeout: p => p,
    markChatSend: noop, markRegenerateConfirm: noop, markEotStage: noop,
    alert: text => errors.push(text), onError: text => { if (text) errors.push(text); },
    setMessages: value => { scope.messages = typeof value === 'function' ? value(scope.messages) : value; },
    setRegenConfirmRequest: value => { scope.regenConfirmRequest = value; },
    buildConversationGetUrl: () => '/test-get', withCachedProjection: x => x,
    rawMessagesToLocal: x => x, decryptIncomingMessagesIfNeeded: x => x,
    applyMessageWindowFromApiPayload: () => { scope.messageWindowMeta = { userCountBefore: 282 }; },
    hydrateFromServerConversation: async () => reload(),
    createAssistantChatStreamSession: () => ({ onEvent: noop, cancelPendingSync: noop }),
  };
  for (const key of ['setConversation','setMessageWindowMeta','setLoading','setStreaming',
    'setStreamingFromResume','setCurrentAssistantBlocks','setThinkingStatus','setStreamingText',
    'setStreamStatus','setReloadPending','onConversationMetaUpdate','markSendQueuePendingFromDone',
    'mergeUsageFromStreamEvent','mergeContextProjectionFromStreamEvent','completeSuspendedBlockByToolCallId',
    'setSubmittingSafetyReviewId']) scope[key] = noop;
  function reload() {
    if (failReload) throw new Error('test reload failure');
    scope.messages = Array.from({ length: 60 }, () => ({ role: 'assistant', content: 'tail' }));
    scope.messageWindowMeta = { userCountBefore: 282 };
    return { messages: scope.messages };
  }
  const detail = { error: 'non_latest_regenerate_requires_confirm', user_messages_to_drop: 1 };
  function record(body) {
    sent.push(JSON.parse(JSON.stringify(body)));
    if (sent.length > 1) { const e = new Error('test transport stopped after capturing retry'); e.name = 'AbortError'; throw e; }
  }
  scope.fetch = async (_url, options) => {
    if (options.method !== 'POST') return { ok: true, json: async () => reload() };
    record(JSON.parse(options.body));
    return { ok: false, status: 409, json: async () => ({ detail }) };
  };
  scope.streamChatV2SubscribeLoop = async (_url, options) => {
    record(options.initialPayload);
    throw Object.assign(new Error('confirmation required'), { detail });
  };
  vm.createContext(scope);
  vm.runInContext(`globalThis.handle = (${source.slice(handler.start, handler.end)}); globalThis.confirm = (${source.slice(confirm.start, confirm.end)});`, scope);
  let retry;
  scope.handleRegenerateRef = { current: (...args) => { retry = scope.handle(...args); return retry; } };
  return { scope, sent, errors, getRetry: () => retry };
}

for (const task of [false, true]) {
  for (const edited of [false, true]) {
    test(`${web ? 'Web' : 'Desktop'} actual 409 -> 60-message reload -> confirm: ${task ? 'task' : 'user'} ${edited ? 'edit' : ''}`, async () => {
      const { scope, sent, errors, getRetry } = environment(task);
      const request = createRegenerateRequest({ convId: 'test-conv', afterUserIndex: 0,
        userCountBefore: 280, reprocessTaskId: task ? 'test-task' : '',
        editedPayload: edited ? { message: [{ type: 'text', text: 'edited' }], flops_refs: [{ id: 'ref' }] } : undefined,
        thinkingStrength: 'high' });
      await scope.handle(request);
      assert.equal(sent.length, 1, JSON.stringify(errors));
      assert.equal(scope.messages.length, 60);
      assert.equal(scope.regenConfirmRequest.request, request);
      scope.confirm();
      await getRetry();
      assert.equal(sent.length, 2, JSON.stringify(errors));
      assert.deepEqual(sent[1], { ...sent[0], confirm_non_latest_regenerate: true });
      assert.equal(task ? sent[1].regenerate_after_task_id : sent[1].after_user_index, task ? 'test-task' : 280);
      assert.deepEqual(errors, []);
    });
  }
}

test('switching conversations does not replay the saved request into a different conversation', async () => {
  const { scope, sent } = environment(true);
  const request = createRegenerateRequest({ convId: 'test-conv', reprocessTaskId: 'test-task' });
  await scope.handle(request);
  scope.conversationIdRef.current = 'other-conv';
  scope.panelId = 'other-conv';
  await scope.handle(request, { confirmNonLatestRegenerate: true });
  assert.equal(sent.length, 1);
});

test('edits and transport bodies cannot mutate the confirmation snapshot', () => {
  const edit = { message: [{ type: 'text', text: 'original' }], flops_refs: [{ id: 'ref' }] };
  const request = createRegenerateRequest({ convId: 'c', afterUserIndex: 3, userCountBefore: 7, editedPayload: edit });
  edit.message[0].text = 'changed';
  const body = regenerateRequestBody(request);
  body.message[0].text = 'transport change';
  body.k_conv_wire = 'ephemeral';
  assert.equal(regenerateRequestBody(request, true).message[0].text, 'original');
  assert.equal(request.payload.after_user_index, 10);
  assert.equal(request.payload.k_conv_wire, undefined);
});

test('reload failure still preserves a confirmable request', async () => {
  const { scope, sent, getRetry } = environment(true, true);
  const request = createRegenerateRequest({ convId: 'test-conv', reprocessTaskId: 'test-task' });
  await scope.handle(request);
  assert.equal(scope.regenConfirmRequest.request, request);
  scope.confirm();
  await getRetry();
  assert.equal(sent.length, 2);
  assert.deepEqual(sent[1], { ...sent[0], confirm_non_latest_regenerate: true });
});

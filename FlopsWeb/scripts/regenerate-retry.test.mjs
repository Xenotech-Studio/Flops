import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import vm from 'node:vm';
import test from 'node:test';
import { createRegenerateRequest, regenerateRequestBody, findRegenerateTarget } from '../src/utils/regenerateRequest.mjs';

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
    regenerateRequestBody, findRegenerateTarget, conversationId: 'test-conv', panelId: 'test-conv',
    conversationIdRef: { current: 'test-conv' }, conversation: {},
    coreApi: { runtimeBaseUrl: '/test-api' }, API_BASE: '/test-api',
    loading: false, streaming: false, messageWindowMeta: { userCountBefore: 280 },
    messages: task ? [{ role: 'task_event', _msg_id: 'test-message', task_event: { task_id: 'test-task' } }] : [{ role: 'user', content: 'old' }],
    agentSwitchBusyRef: { current: false }, manualStopRef: { current: true },
    outboundStreamAbortRef: { current: null }, currentStreamAbortRef: { current: null },
    currentStreamSessionRef: { current: null },
    getCachedKConv: () => null, getAuthHeaders: () => ({}),
    conversationRefsApi: { prepare: async () => ({}) },
    flopsRefsUnavailable: () => false, withTimeout: p => p,
    markChatSend: noop, markRegenerateConfirm: noop, markEotStage: noop,
    alert: text => errors.push(text), onError: text => { if (text) errors.push(text); },
    setMessages: value => { scope.messages = typeof value === 'function' ? value(scope.messages) : value; },
    setMessageWindowMeta: value => { scope.messageWindowMeta = value; },
    setRegenConfirmRequest: value => { scope.regenConfirmRequest = value; },
    buildConversationGetUrl: () => '/test-get', withCachedProjection: x => x,
    rawMessagesToLocal: x => x, decryptIncomingMessagesIfNeeded: x => x,
    applyMessageWindowFromApiPayload: () => { scope.messageWindowMeta = { userCountBefore: 282 }; },
    hydrateFromServerConversation: async () => reload(),
    createAssistantChatStreamSession: () => ({ onEvent: noop, cancelPendingSync: noop }),
  };
  for (const key of ['setConversation','setLoading','setStreaming',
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
    scope.atSend = structuredClone({ messages: scope.messages, messageWindowMeta: scope.messageWindowMeta });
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
      const request = createRegenerateRequest({ convId: 'test-conv', afterUserIndex: task ? undefined : 0,
        userCountBefore: 280, reprocessMessageId: task ? 'test-message' : '',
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
      assert.equal(task ? sent[1].regenerate_after_message_id : sent[1].after_user_index, task ? 'test-message' : 280);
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

const events = [
  { role: 'user' },
  { role: 'task_event', _msg_id: 'older', task_event: { task_id: 'same' } },
  { role: 'assistant' },
  { role: 'task_event', _msg_id: 'selected', task_event: { task_id: 'same' } },
  { role: 'user', isMeta: true },
  { role: 'assistant' },
];
test('exact ID selects the clicked duplicate event, keeping it and dropping adjacent meta', async () => {
  const { scope, sent, getRetry } = environment(true, true);
  scope.messages = structuredClone(events);
  const request = createRegenerateRequest({ convId: 'test-conv', reprocessMessageId: 'selected' });
  assert.equal(findRegenerateTarget(events, request), 3);
  await scope.handle(request);
  assert.deepEqual(JSON.parse(JSON.stringify(scope.messages)), events.slice(0, 4));
  assert.equal(sent[0].regenerate_after_message_id, 'selected');
  assert.equal('after_user_index' in sent[0], false);
  assert.equal('regenerate_after_task_id' in sent[0], false);
  scope.messages = [];
  scope.confirm();
  await getRetry();
  assert.deepEqual(sent[1], { ...sent[0], confirm_non_latest_regenerate: true });
});
test('legacy duplicate task IDs fail visibly; absent IDs do not fall back to a user', async () => {
  const legacy = createRegenerateRequest({ convId: 'test-conv', reprocessTaskId: 'same' });
  assert.throws(() => findRegenerateTarget(events, legacy), /多条后台提醒/);
  const { scope, sent, errors } = environment(true);
  await scope.handle(createRegenerateRequest({ convId: 'test-conv', reprocessMessageId: 'missing' }));
  assert.equal(sent.length, 0);
  assert.ok(errors.length);
});
test('task and user anchors are mutually exclusive', () => {
  for (const input of [
    { afterUserIndex: 0, reprocessMessageId: 'm' },
    { afterUserIndex: 0, reprocessTaskId: 't' },
    { reprocessMessageId: 'm', reprocessTaskId: 't' },
  ]) assert.throws(() => createRegenerateRequest({ convId: 'c', ...input }), /只能选择一种/);
});
test('message conversion and card callback retain the persisted message ID', () => {
  const transform = readFileSync(resolve(root, 'src/utils/messageTransform.js'), 'utf8');
  const tree = parse(transform, { sourceType: 'module', plugins: ['jsx'] });
  const found = [];
  function visit(n) {
    if (!n || typeof n !== 'object') return;
    if (n.type === 'FunctionDeclaration' && ['taskEventToLocal', 'taskEventToBlock'].includes(n.id?.name)) found.push(n);
    for (const v of Object.values(n)) if (Array.isArray(v)) v.forEach(visit); else if (v && typeof v === 'object') visit(v);
  }
  visit(tree);
  assert.equal(found.length, 2);
  for (const n of found) {
    const fn = vm.runInNewContext(`(${transform.slice(n.start, n.end)})`);
    assert.equal(fn({ _msg_id: 'selected', task_event: { task_id: 'same' } })._msg_id, 'selected');
  }
  const cards = readFileSync(resolve(root, 'src/components/VirtualMessageList.jsx'), 'utf8');
  assert.match(cards, /const messageId = (?:msg|tmsg)\._msg_id/);
  assert.match(cards, /requestReprocess\(messageId\)/);
  assert.match(source, /reprocessMessageId: mid/);
});

for (const task of [false, true]) {
  test(`confirmation restores ${task ? 'event boundary' : 'edited bubble'} after the target left the window`, async () => {
    const { scope, getRetry } = environment(task);
    const request = createRegenerateRequest({ convId: 'test-conv', afterUserIndex: task ? undefined : 0,
      userCountBefore: 280, reprocessMessageId: task ? 'test-message' : '',
      editedPayload: task ? undefined : { message: 'new text', flops_refs: [{ id: 'edited-ref' }] } });
    await scope.handle(request);
    assert.equal(scope.messages.length, 60);
    scope.confirm();
    await getRetry();
    assert.equal(scope.atSend.messages.length, 1);
    assert.equal(scope.atSend.messageWindowMeta.userCountBefore, 280);
    if (task) assert.equal(scope.atSend.messages[0]._msg_id, 'test-message');
    else {
      assert.equal(scope.atSend.messages[0].content, 'new text');
      assert.equal(scope.atSend.messages[0].metadata.flops_refs[0].id, 'edited-ref');
    }
  });
}

test('real edit handler and confirmation callback over loopback HTTP', {
  skip: !process.env.FLOPS_EDIT_PROBE_URL,
}, async () => {
  const base = process.env.FLOPS_EDIT_PROBE_URL;
  const cid = process.env.FLOPS_EDIT_PROBE_CID;
  const index = Number(process.env.FLOPS_EDIT_PROBE_INDEX);
  const edit = process.env.FLOPS_EDIT_PROBE_CONTENT || 'edited new content';
  const task = process.env.FLOPS_EDIT_PROBE_TASK === '1';
  const { scope, getRetry } = environment(task);
  const initial = await (await fetch(`${base}/fixture/history`)).json();
  scope.messages = initial;
  scope.messageWindowMeta = { userCountBefore: 0 };
  scope.conversationIdRef.current = cid;
  scope.panelId = cid;
  const traces = [];
  async function send(body) {
    const display = structuredClone(scope.messages);
    const response = await fetch(`${base}/api/conversations/${cid}/chat_v2`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    const data = await response.json();
    traces.push({ body, status: response.status, display, response: data });
    if (response.ok) {
      // Stop at the accepted transport boundary: no model or external tools run.
      throw Object.assign(new Error('probe accepted'), { name: 'AbortError' });
    }
    return { ok: false, status: response.status, json: async () => data };
  }
  scope.fetch = async (_url, options) => {
    if (options.method === 'POST') return send(JSON.parse(options.body));
    return { ok: true, json: async () => ({ messages: initial }) };
  };
  scope.hydrateFromServerConversation = async () => {
    scope.messages = initial;
    scope.messageWindowMeta = { userCountBefore: 0 };
  };
  scope.streamChatV2SubscribeLoop = async (_url, options) => {
    const response = await send(options.initialPayload);
    throw Object.assign(new Error('confirmation required'), await response.json());
  };
  const request = createRegenerateRequest({ convId: cid,
    afterUserIndex: task ? undefined : index, reprocessMessageId: task ? initial[1]._msg_id : '',
    editedPayload: task ? undefined : { message: edit, flops_refs: [] },
  });
  await scope.handle(request);
  if (index === 0) {
    assert.equal(traces[0].status, 409);
    scope.confirm();
    await getRetry();
    assert.equal(traces.length, 2);
    assert.deepEqual(traces[1].body, { ...traces[0].body, confirm_non_latest_regenerate: true });
  }
  assert.equal(traces.at(-1).status, 200);
  if (!task) {
    assert.equal(traces.at(-1).body.message, edit);
    assert.equal(traces.at(-1).display.at(-1).content, edit);
  } else {
    assert.equal(traces.at(-1).display.at(-1)._msg_id, initial[1]._msg_id);
  }
  console.log('EDIT_HTTP_TRACE', JSON.stringify({ client: web ? 'Web' : 'Desktop', traces }));
});

test('confirmation preserves the edited multimodal content and reference snapshot', async () => {
  const { scope, getRetry } = environment(false);
  const content = [{ type: 'text', text: 'new instruction' },
    { type: 'image_url', image_url: { url: 'https://example.invalid/new.png' } },
    { type: 'flops_attachment', url: 'https://example.invalid/new.pdf', filename: 'new.pdf' }];
  const request = createRegenerateRequest({ convId: 'test-conv', afterUserIndex: 0,
    userCountBefore: 280, editedPayload: { message: content, flops_refs: [{ id: 'new-ref' }] } });
  await scope.handle(request);
  scope.confirm();
  await getRetry();
  assert.deepEqual(scope.atSend.messages[0].content, content);
  assert.deepEqual(scope.atSend.messages[0].metadata.flops_refs, [{ id: 'new-ref' }]);
});

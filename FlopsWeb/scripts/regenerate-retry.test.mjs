import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { dirname, resolve } from 'node:path';
import vm from 'node:vm';
import test from 'node:test';
import { createRegenerateRequest, regenerateRequestBody, findRegenerateTarget, resolveRegenerateAnchor } from '../src/utils/regenerateRequest.mjs';

const require = createRequire(import.meta.url);
const { parse } = require('@babel/parser');
const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const web = existsSync(resolve(root, 'src/pages/Chat.jsx'));
const source = readFileSync(resolve(root, web ? 'src/pages/Chat.jsx' : 'src/components/ChatConversationPanel.jsx'), 'utf8');
const ast = parse(source, { sourceType: 'module', plugins: ['jsx'] });
let handler, confirm, requestHandler;
function walk(node) {
  if (!node || typeof node !== 'object') return;
  if (node.type === 'VariableDeclarator' && node.id?.name === 'handleRegenerate') handler = node.init;
  if (node.type === 'VariableDeclarator' && node.id?.name === 'requestRegenerate') requestHandler = node.init.arguments[0];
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
    createRegenerateRequest, regenerateRequestBody, findRegenerateTarget, thinkingStrength: undefined, conversationId: 'test-conv', panelId: 'test-conv',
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
  vm.runInContext(`globalThis.handle = (${source.slice(handler.start, handler.end)}); globalThis.confirm = (${source.slice(confirm.start, confirm.end)}); globalThis.request = (${source.slice(requestHandler.start, requestHandler.end)});`, scope);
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

// Preserve message identities through the real converter, including Desktop's
// CommonJS package boundary (the renderer source itself is an ES module).
const transformPath = resolve(root, 'src/utils/messageTransform.js');
// A data: module cannot resolve relative specifiers, so link every relative
// import against the real file instead of listing them one by one.
const linkedTransformSource = readFileSync(transformPath, 'utf8').replace(
  /(\bfrom\s*)(['"])(\.{1,2}\/[^'"]+)\2/g,
  (_m, from, _q, spec) => from + JSON.stringify(new URL(spec, pathToFileURL(transformPath)).href),
);
const { rawMessagesToLocal } = await import(`data:text/javascript,${encodeURIComponent(linkedTransformSource)}`);
const listSource = readFileSync(resolve(root, 'src/components/VirtualMessageList.jsx'), 'utf8');
let replyClick;
function findReplyClick(node) {
  if (!node || typeof node !== 'object') return;
  if (node.type === 'VariableDeclarator' && node.id?.name === 'onRegenerateForThis') replyClick = node.init;
  for (const child of Object.values(node)) {
    if (Array.isArray(child)) child.forEach(findReplyClick);
    else if (child && typeof child === 'object') findReplyClick(child);
  }
}
findReplyClick(parse(listSource, { sourceType: 'module', plugins: ['jsx'] }));

function clickReply(scope, msg) {
  scope.msg = msg;
  scope.anchor = resolveRegenerateAnchor([msg], 0);
  scope.requestRegenerate = target => scope.request(target);
  vm.runInContext(`(${listSource.slice(replyClick.start, replyClick.end)})()`, scope);
}

for (const windowOffset of [0, 1253, 9999]) {
  test(`last reply with no user in its window ignores offset ${windowOffset}`, async () => {
    const { scope, sent, errors, getRetry } = environment(false);
    scope.messages = rawMessagesToLocal([
      { role: 'assistant', _msg_id: 'a1', run_id: 'r', content: 'step' },
      { role: 'tool', tool_call_id: 't', content: 'result' },
      { role: 'assistant', _msg_id: 'a2', run_id: 'r', content: 'final' },
    ]);
    scope.messageWindowMeta = { userCountBefore: windowOffset };
    clickReply(scope, scope.messages.at(-1));
    await getRetry();
    assert.deepEqual(sent[0], { regenerate: true, regenerate_reply_message_id: 'a2' });
    assert.equal(findRegenerateTarget(scope.messages, scope.regenConfirmRequest.request, windowOffset), -1);
    assert.deepEqual(errors, []); // No local-window guard blocks HTTP.
  });
}

test('leading injection keeps its arrival, trigger counts as one independent user', () => {
  const local = rawMessagesToLocal([
    { role: 'user', _msg_id: 'injected', arrival: 'injection', content: 'injected' },
    { role: 'assistant', _msg_id: 'a', run_id: 'old', content: 'reply' },
    { role: 'user', _msg_id: 'trigger', arrival: 'trigger', content: 'queued' },
    { role: 'assistant', _msg_id: 'b', run_id: 'new', content: 'reply' },
  ]);
  assert.equal(local[0].arrival, 'injection');
  assert.equal(local.filter(m => m.role === 'user' && !m.isMeta && m.arrival !== 'injection').length, 1);
  const user = createRegenerateRequest({ convId: 'c', afterUserIndex: 0, userCountBefore: 1253 });
  assert.equal(local[findRegenerateTarget(local, user, 1253)]._msg_id, 'trigger');
});

test('display-only outbox user cannot change the reply anchor or retained boundary', async () => {
  const { scope, sent, getRetry } = environment(false);
  scope.messages = [{ role: 'user', _msg_id: 'trigger', arrival: 'trigger', content: 'input' },
    { role: 'assistant', _msg_id: 'reply', content: 'answer' }];
  // The rendered list can contain more local users than canonical messages.
  const display = [{ role: 'user', content: 'unacknowledged local outbox' }, ...scope.messages];
  clickReply(scope, display.at(-1));
  await getRetry();
  assert.deepEqual(sent[0], { regenerate: true, regenerate_reply_message_id: 'reply' });
  assert.equal(scope.atSend.messages.at(-1)._msg_id, 'trigger');
});

test('reply confirmation reuses the assistant ID after reload removed every input', async () => {
  const { scope, sent, getRetry } = environment(false);
  scope.messages = [{ role: 'assistant', _msg_id: 'reply', content: 'answer' }];
  clickReply(scope, scope.messages[0]); await getRetry();
  scope.confirm(); await getRetry();
  assert.deepEqual(sent[1], { regenerate: true, regenerate_reply_message_id: 'reply', confirm_non_latest_regenerate: true });
});

test('reply anchor cannot be combined with a user ordinal, task anchor, or user edit', () => {
  for (const extra of [{ afterUserIndex: 0 }, { reprocessMessageId: 'event' },
    { reprocessTaskId: 'task' }, { editedPayload: 'edited' }]) {
    assert.throws(() => createRegenerateRequest({ convId: 'c', replyMessageId: 'reply', ...extra }));
  }
});

test('actual last-reply button -> handler -> isolated HTTP -> canonical history', {
  skip: !process.env.FLOPS_REPLY_PROBE_URL,
}, async () => {
  const base = process.env.FLOPS_REPLY_PROBE_URL;
  const fixture = await (await fetch(`${base}/fixture/history`)).json();
  const { scope, getRetry } = environment(false);
  const canonical = rawMessagesToLocal(fixture.messages);
  scope.messages = canonical;
  scope.messageWindowMeta = { userCountBefore: fixture.offset };
  scope.conversationId = fixture.cid;
  scope.conversationIdRef.current = fixture.cid;
  scope.panelId = fixture.cid;
  const traces = [];
  async function send(body) {
    const response = await fetch(`${base}/api/conversations/${fixture.cid}/chat_v2`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    const data = await response.json();
    traces.push({ body, status: response.status,
      optimisticBoundary: findRegenerateTarget(canonical, { convId: fixture.cid, payload: body }, fixture.offset),
      response: data });
    if (response.ok) throw Object.assign(new Error('probe accepted'), { name: 'AbortError' });
    return { ok: false, status: response.status, json: async () => data };
  }
  scope.fetch = async (_url, options) => options.method === 'POST'
    ? send(JSON.parse(options.body))
    : { ok: true, json: async () => ({ messages: canonical }) };
  scope.hydrateFromServerConversation = async () => { scope.messages = canonical; };
  scope.streamChatV2SubscribeLoop = async (_url, options) => {
    const response = await send(options.initialPayload);
    throw Object.assign(new Error('confirmation required'), await response.json());
  };
  // The display may include an outbox user that is absent from canonical history.
  const display = fixture.outbox ? [{ role: 'user', content: 'local outbox' }, ...canonical] : canonical;
  const clicked = fixture.older ? display.find(m => m.role === 'assistant') : display.at(-1);
  if (fixture.mode === 'edit-user') {
    scope.idx = 0; scope.resolveRegenerateAnchor = resolveRegenerateAnchor; scope.anchor = resolveRegenerateAnchor(scope.messages, 0);
    scope.requestRegenerate = (target, edit) => scope.request(target, edit);
    vm.runInContext(`(${callbackIn(listSource, 'function renderUserAtIdx', 'requestRegenerate')})(9999, { message: 'fixture edited' })`, scope);
  } else if (fixture.mode.startsWith('empty') || fixture.mode.startsWith('error')) {
    clickSpecial(scope, fixture.mode.startsWith('empty') ? 'empty' : 'error');
  } else clickReply(scope, clicked);
  await getRetry();
  if (fixture.older || fixture.mode === 'edit-user') {
    assert.equal(traces[0].status, 409);
    scope.confirm(); await getRetry();
    assert.deepEqual(traces[1].body, { ...traces[0].body, confirm_non_latest_regenerate: true });
  }
  assert.equal(traces.at(-1)?.status, 200, JSON.stringify(traces));
  if (fixture.mode.startsWith('empty') || fixture.mode === 'error-user' || fixture.mode === 'edit-user') assert.equal(traces[0].body.regenerate_user_message_id, fixture.expected);
  else assert.equal(traces[0].body.regenerate_reply_message_id, clicked._msg_id);
  assert.equal(traces[0].body.after_user_index, undefined);
  const stored = await (await fetch(`${base}/fixture/canonical`)).json();
  // An edit changes the anchor's model-visible content, so storage reissues its id;
  // the regenerated tail is the anchor's current version.
  const current = fixture.mode === 'edit-user'
    ? (await (await fetch(`${base}/fixture/current/${fixture.expected}`)).json()).id
    : fixture.expected;
  if (fixture.mode === 'edit-user') assert.notEqual(current, fixture.expected);
  assert.equal(stored.at(-1)._msg_id, current);
  console.log('REPLY_HTTP_TRACE', JSON.stringify({ client: web ? 'Web' : 'Desktop',
    mode: fixture.mode, clicked: clicked._msg_id, traces, storedTail: stored.at(-1) }));
});

// Extract the actual secondary button callbacks, not just the request builder.
function callbackIn(source, marker, attribute) {
  let found;
  function visit(n) {
    if (!n || typeof n !== 'object') return;
    if (n.type === 'JSXAttribute' && n.name.name === attribute && n.start > source.indexOf(marker) && !found) found = n.value.expression;
    for (const v of Object.values(n)) { if (Array.isArray(v)) v.forEach(visit); else if (v && typeof v === 'object') visit(v); }
  }
  visit(parse(source, { sourceType: 'module', plugins: ['jsx'] }));
  assert.ok(found, marker);
  return source.slice(found.start, found.end);
}
const emptyClick = callbackIn(listSource, "case 'no-reply':", 'onRegenerate');
const errorSource = web ? listSource : readFileSync(resolve(root, 'src/components/ChatConversationMessages.jsx'), 'utf8');
const errorClick = web ? null : callbackIn(errorSource, 'const renderErrorRow', 'onClick');
function findNamed(source, name) {
  let found;
  function visit(n) {
    if (!n || typeof n !== 'object') return;
    if (n.type === 'FunctionDeclaration' && n.id?.name === name) found = n;
    if (n.type === 'VariableDeclarator' && n.id?.name === name) found = n.init.arguments[0];
    for (const v of Object.values(n)) { if (Array.isArray(v)) v.forEach(visit); else if (v && typeof v === 'object') visit(v); }
  }
  visit(parse(source, { sourceType: 'module', plugins: ['jsx'] }));
  return source.slice(found.start, found.end);
}
function renderSecondary(scope, kind) {
  const text = kind === 'empty' ? findNamed(listSource, 'renderVRow') : findNamed(errorSource, 'renderErrorRow');
  const input = `globalThis.renderSecondary = (${text});`;
  const { code } = web ? require('esbuild').transformSync(input, { loader: 'jsx', jsxFactory: 'h' }) : require('@babel/core').transformSync(input, {
    configFile: false, babelrc: false,
    plugins: [[require('@babel/plugin-transform-react-jsx'), { pragma: 'h' }]],
  });
  Object.assign(scope, {
    resolveRegenerateAnchor, assistantBubbleName: 'Flops', MarkdownContent: 'MarkdownContent',
    conversationFetchLoading: false, h: (tag, props, ...children) => ({ tag, props, children }),
  });
  vm.runInContext(code, scope);
  return scope.renderSecondary(kind === 'empty' ? { k: 'no-reply', i: scope.messages.length - 1 } : scope.messages.length - 1);
}
function findAction(tree) {
  if (!tree || typeof tree !== 'object') return null;
  if (tree.props?.onRegenerate || tree.props?.onClick) return tree.props;
  return tree.children?.flat(Infinity).map(findAction).find(Boolean) || null;
}
function clickSpecial(scope, kind) {
  if (kind === 'error') scope.messages = [...scope.messages, { role: web ? 'assistant' : 'error', content: 'fixture failure' }];
  scope.requestRegenerate = target => scope.request(target);
  if (kind === 'error' && web) {
    scope.anchor = resolveRegenerateAnchor(scope.messages, scope.messages.length - 1);
    vm.runInContext(`(${listSource.slice(replyClick.start, replyClick.end)})()`, scope);
  } else {
    const action = findAction(renderSecondary(scope, kind));
    assert.ok(action); assert.ok(!action.disabled && !action.regenerateDisabled);
    (action.onClick || action.onRegenerate)();
  }
}
for (const kind of ['empty', 'error']) {
  test(`${kind} button uses durable input ID and confirmation keeps it`, async () => {
    const { scope, sent, errors, getRetry } = environment(false);
    scope.messages = [{ role: 'user', _msg_id: 'u', arrival: 'trigger', content: 'input' }];
    scope.messageWindowMeta = { userCountBefore: 9999 };
    clickSpecial(scope, kind); await getRetry();
    assert.deepEqual(sent[0], { regenerate: true, regenerate_user_message_id: 'u' });
    scope.confirm(); await getRetry();
    assert.deepEqual(sent[1], { ...sent[0], confirm_non_latest_regenerate: true });
    assert.deepEqual(errors, []);
  });
}
test('single resolver handles persisted replies, injections, events and unacknowledged inputs', () => {
  const user = { role: 'user', _msg_id: 'u', arrival: 'trigger' };
  assert.deepEqual(resolveRegenerateAnchor([user, { role: 'error' }], 1), { userMessageId: 'u' });
  assert.deepEqual(resolveRegenerateAnchor([{ role: 'assistant', _msg_id: 'a' }, { role: 'error' }], 1), { replyMessageId: 'a' });
  assert.deepEqual(resolveRegenerateAnchor([user, { role: 'user', _msg_id: 'i', arrival: 'injection' }], 1), { userMessageId: 'u' });
  assert.deepEqual(resolveRegenerateAnchor([{ role: 'task_event', _msg_id: 'event' }, { role: 'error' }], 1), { reprocessMessageId: 'event' });
  assert.equal(resolveRegenerateAnchor([user, { role: 'user' }, { role: 'error' }], 2), null);
  assert.equal(resolveRegenerateAnchor([{ role: 'error' }], 0), null);
  // Unpersisted assistant replies carrying an unhydrated trigger task_event must not cross into an earlier turn.
  assert.equal(resolveRegenerateAnchor([user, { role: 'assistant', _msg_id: 'a0' }, { role: 'assistant', blocks: [{ type: 'task_event', arrival: 'trigger' }] }], 2), null);
  assert.equal(resolveRegenerateAnchor([user, { role: 'assistant', _msg_id: 'a0' }, { role: 'assistant', blocks: [{ type: 'task_event', arrival: 'trigger' }] }, { role: 'error' }], 3), null);
  assert.deepEqual(resolveRegenerateAnchor([user, { role: 'assistant', _msg_id: 'a0' }, { role: 'task_event', _msg_id: 'event' }, { role: 'assistant', content: 'live' }], 3), { reprocessMessageId: 'event' });
});
test('user edit adapter discards shared component ordinal and binds input identity', async () => {
  const { scope, sent, getRetry } = environment(false);
  scope.messages = [{ role: 'user', _msg_id: 'u', content: 'old' }];
  scope.idx = 0; scope.resolveRegenerateAnchor = resolveRegenerateAnchor; scope.anchor = resolveRegenerateAnchor(scope.messages, 0);
  scope.requestRegenerate = (target, edit) => scope.request(target, edit);
  const cb = callbackIn(listSource, 'function renderUserAtIdx', 'requestRegenerate');
  vm.runInContext(`(${cb})(9999, { message: 'edited' })`, scope);
  await getRetry();
  assert.deepEqual(sent[0], { regenerate: true, regenerate_user_message_id: 'u', message: 'edited' });
});

test('all product regeneration buttons use stable targets, never window ordinals', () => {
  for (const text of [listSource, errorSource]) {
    assert.doesNotMatch(text, /requestRegenerate\((?:noReplyJ|afterUserIndexErr|afterUserIndex|userIndex|[0-9])/);
  }
  assert.match(source, /if \(!target \|\| typeof target !== 'object'\) return/);
  assert.match(source, /requestRegenerate\(\{ reprocessMessageId: mid \}\)/);
});

test('empty placeholder is built from its message position, not a user ordinal', () => {
  const { scope } = environment(false);
  Object.assign(scope, { contextCompressPlacement: null, conversationFetchLoading: false,
    mergeStreamIntoLastAssistant: false, resolveRegenerateAnchor });
  scope.messages = [{ role: 'user', _msg_id: 'u', arrival: 'trigger' }];
  scope.userCountBefore = [9999, 10000];
  const rows = vm.runInContext(`(${findNamed(listSource, 'virtualRows')})()`, scope);
  assert.equal(rows.at(-1).k, 'no-reply'); assert.equal(rows.at(-1).i, 0);
  scope.messages = [{ role: 'user', content: 'unacknowledged' }];
  assert.equal(findAction(renderSecondary(scope, 'empty')).regenerateDisabled, true);
});

test('standard reply reprocesses the exact website event even when it arrived as an injection', () => {
  const registered = { role: 'task_event', _msg_id: 'registered', arrival: 'trigger' };
  const terminal = { role: 'task_event', _msg_id: 'terminal', arrival: 'injection' };
  const reply = { role: 'assistant', _msg_id: 'reply',
    metadata: { background_event_anchor: 'terminal' } };
  const messages = [registered, terminal, reply];
  const anchor = resolveRegenerateAnchor(messages, 2);
  assert.deepEqual(anchor, { replyMessageId: 'reply' });
  const request = createRegenerateRequest({ convId: 'c', ...anchor });
  assert.equal(findRegenerateTarget(messages, request), 1);
  assert.equal(findRegenerateTarget([registered, reply], request), -1);
  const previous = { role: 'assistant', blocks: [{ type: 'task_event', _msg_id: 'terminal' }] };
  assert.equal(findRegenerateTarget([registered, previous, reply], request), 1);
});

test('history coalescing keeps the anchor for the same canonical reply ID shown by the toolbar', async () => {
  const { rawMessagesToLocal } = await import('../src/utils/messageTransform.js');
  const messages = rawMessagesToLocal([
    { role: 'user', kind: 'task_event', isMeta: true, _msg_id: 'terminal', arrival: 'injection' },
    { role: 'assistant', _msg_id: 'first', run_id: 'run', content: 'Starting' },
    { role: 'assistant', _msg_id: 'last', run_id: 'run', content: 'Done',
      metadata: { background_event_anchor: 'terminal' } },
  ]);
  assert.equal(messages[1]._msg_id, 'last');
  assert.equal(messages[1].metadata.background_event_anchor, 'terminal');
  const request = createRegenerateRequest({ convId: 'c', ...resolveRegenerateAnchor(messages, 1) });
  assert.equal(findRegenerateTarget(messages, request), 0);
});

// NODE_PATH=/tmp/flops-strength-test-deps/node_modules node --test scripts/thinking-strength-persistence.test.mjs
// jsdom is a test-only dependency installed under /tmp, as in thinking-strength-picker.test.mjs.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { webcrypto } from 'node:crypto';
import vm from 'node:vm';
import { createInputOutbox } from '../src/utils/inputOutbox.mjs';
import { startInputPresentation } from '../src/utils/inputPresentation.mjs';
import { createRegenerateRequest, regenerateRequestBody } from '../src/utils/regenerateRequest.mjs';

const require = createRequire(import.meta.url);
const { JSDOM } = require('jsdom');
const { build } = require('esbuild');
const { parse } = require('@babel/parser');
const root = fileURLToPath(new URL('../', import.meta.url));
const source = readFileSync(new URL('../src/pages/Chat.jsx', import.meta.url), 'utf8');
const declarations = new Map();
let preferenceDeclaration, picker;
function walk(node) {
  if (!node || typeof node !== 'object') return;
  if (node.type === 'VariableDeclaration') {
    for (const declaration of node.declarations) {
      if (declaration.id.name) declarations.set(declaration.id.name, { node, init: declaration.init });
      if (declaration.init?.callee?.name === 'useThinkingStrength') preferenceDeclaration = node;
    }
  }
  if (node.type === 'JSXElement' && node.openingElement.name.name === 'ThinkingStrengthPicker') picker = node;
  for (const child of Object.values(node)) {
    if (Array.isArray(child)) child.forEach(walk);
    else if (child && typeof child === 'object') walk(child);
  }
}
walk(parse(source, { sourceType: 'module', plugins: ['jsx'] }));
const code = (node) => source.slice(node.start, node.end);
assert.ok(preferenceDeclaration && picker, 'exercise the Chat preference binding and real Picker');
const projection = ['modelOptions', 'effectiveSelectedModel', 'currentThinkingStrengths', 'defaultThinkingStrength']
  .map(name => code(declarations.get(name).node)).join('\n');
const bundle = await build({
  stdin: {
    contents: `import React, { useMemo, useLayoutEffect, StrictMode } from 'react';
      import { createRoot } from 'react-dom/client';
      import { flushSync } from 'react-dom';
      import ThinkingStrengthPicker from './src/components/ThinkingStrengthPicker.jsx';
      import { useThinkingStrength } from './src/hooks/useThinkingStrength.js';
      import { marketIdOf } from './src/utils/models.js';
      function App({ apiBase: API_BASE, user, authenticated, conversationId, conversation, modelConfigSnapshot }) {
        ${projection}
        ${code(preferenceDeclaration)}
        useLayoutEffect(() => { window.selection = { thinkingStrength, adoptDraftThinkingStrength }; });
        return ${code(picker)};
      }
      let root = createRoot(document.getElementById('root'));
      window.render = props => flushSync(() => root.render(<StrictMode><App {...props} /></StrictMode>));
      window.click = el => flushSync(() => el.click());
      window.unmount = () => flushSync(() => root.unmount());
      window.remount = props => { window.unmount(); root = createRoot(document.getElementById('root')); window.render(props); };`,
    loader: 'jsx', resolveDir: root,
  },
  bundle: true, write: false, format: 'iife', platform: 'browser', jsx: 'automatic',
  define: { 'process.env.NODE_ENV': '"test"' },
});

const MODEL = 'owner-a:provider/test-model';
const OTHER_OWNER = 'owner-b:provider/test-model';
const OTHER_MODEL = 'owner-a:provider/other-model';
const strengths = ['low', 'medium', 'high', 'xhigh', 'max', 'disabled'];
const labels = { high: '高', xhigh: '极高', max: '最高', low: '低', medium: '中', ultra: 'Ultra' };
const config = () => ({
  selected_model: MODEL,
  available_models: { Primary: MODEL, Owner: OTHER_OWNER, Other: OTHER_MODEL },
  model_thinking_strengths: { 'provider/test-model': [...strengths], 'provider/other-model': [...strengths] },
});

function mount(t) {
  const dom = new JSDOM('<div id="root"></div>', { url: 'https://fixture.invalid', runScripts: 'outside-only' });
  const { window } = dom;
  window.eval(bundle.outputFiles[0].text);
  let props = {
    apiBase: '/api', user: { id: 'fixture-user-a' }, authenticated: true,
    conversationId: 'fixture-conversation-a', conversation: { id: 'fixture-conversation-a', model: MODEL },
    modelConfigSnapshot: config(),
  };
  window.render(props);
  t.after(() => { window.unmount(); window.close(); });
  return {
    window,
    get value() { return window.selection.thinkingStrength; },
    render(patch = {}) { props = { ...props, ...patch }; window.render(props); },
    refresh() { window.remount(props); },
    choose(value) {
      window.click(window.document.querySelector('.model-trigger'));
      const option = [...window.document.querySelectorAll('[role="option"]')]
        .find(el => el.querySelector('.model-option-label').textContent === labels[value]);
      assert.ok(option, `real Picker must offer ${value}`);
      window.click(option);
      assert.equal(window.document.querySelector('.model-value').textContent, `思考·${labels[value]}`);
    },
    saved() {
      return Object.fromEntries(Object.entries(window.localStorage).filter(([key]) => key.startsWith('flops_thinking_strength:')));
    },
    conversation(id, model = MODEL) { this.render({ conversationId: id, conversation: { id, model } }); },
    model(model) { this.render({ conversation: { ...props.conversation, model } }); },
  };
}

// Execute the complete production send callback through fetch, with UI/crypto services stubbed.
// The wire body, frozen retry override and draft-adoption call are not copied into the test.
function transport(ui, { draft = false } = {}) {
  const sent = [], errors = [];
  const noop = () => {};
  const outbox = createInputOutbox(ui.window.localStorage, { encode: JSON.stringify, decode: JSON.parse });
  const scope = {
    crypto: webcrypto, AbortController, TextDecoder, structuredClone, console: { warn: noop, error: (...v) => errors.push(v) },
    window: { dispatchEvent: noop, alert: text => errors.push(text) }, Event: ui.window.Event,
    API_BASE: '/api', conversationId: draft ? undefined : 'fixture-conversation-a',
    conversation: draft ? null : { id: 'fixture-conversation-a' },
    thinkingStrength: ui.value, adoptDraftThinkingStrength: ui.window.selection.adoptDraftThinkingStrength,
    loading: false, streaming: false, messages: [], draftAgentId: '',
    normalizeQueueContent: value => value || '', buildChatOutboundMessage: text => text,
    startInputPresentation, getAuthHeaders: () => ({}), withClientInstanceHeader: headers => headers,
    getCachedKConv: () => null, requireDurableProtocol: async () => {},
    conversationRefsApi: { prepare: async () => ({}) }, inputOutboxFor: () => outbox,
    navigate: path => ui.conversation(path.split('/').pop()),
    alert: text => errors.push(text),
  };
  for (const name of ['conversationIdRef', 'outboundStreamAbortRef', 'pendingSnapToEndRef',
    'pendingNewChatFlowtaskProjectIdRef', 'pendingNewChatFlowtaskFolderIdRef', 'pendingNewChatEncryptedRef',
    'skipOutboundStreamResetOnRouteRef', 'deferConversationGetUntilStreamDoneRef']) scope[name] = { current: null };
  scope.conversationIdRef.current = scope.conversationId;
  for (const name of ['setLoading', 'setCurrentAssistantBlocks', 'setThinkingStatus', 'setDirectInputs',
    'setStreaming', 'setStreamingFromResume', 'setConversation', 'setStreamingContinuesLastAssistant']) scope[name] = noop;
  scope.fetch = async (url, options) => {
    if (url === '/api/conversations') return { ok: true, json: async () => ({ id: 'fixture-created', model: MODEL }) };
    const body = JSON.parse(options.body);
    sent.push({ url, body });
    if (!options.signal) return {
      ok: true, headers: { get: () => null },
      json: async () => ({ protocol: 2, receipt: { client_msg_id: body.client_msg_id } }),
    };
    throw Object.assign(new Error('stop after recording the actual request'), { name: 'AbortError' });
  };
  vm.createContext(scope);
  const durableSource = readFileSync(new URL('../src/utils/durableInput.js', import.meta.url), 'utf8');
  const retain = parse(durableSource, { sourceType: 'module' }).program.body
    .find(node => node.declaration?.id?.name === 'retainInput').declaration;
  vm.runInContext(`${durableSource.slice(retain.start, retain.end)}\nglobalThis.send = ${code(declarations.get('sendMessage').init)};`, scope);
  return {
    scope, sent, outbox,
    async send(options = {}) {
      await scope.send({ overrideText: 'synthetic regression message', ...options });
      assert.deepEqual(errors, [], 'production send callback must reach fetch without errors');
      assert.ok(sent.length);
      return sent.at(-1).body;
    },
  };
}

for (const strength of ['high', 'xhigh', 'max']) {
  test(`real Picker -> storage -> remount -> actual chat_v2 request retains ${strength}`, async t => {
    const ui = mount(t);
    ui.choose(strength);
    assert.deepEqual(Object.values(ui.saved()), [strength]);
    ui.refresh();
    assert.equal(ui.value, strength);
    assert.equal(ui.window.document.querySelector('.model-value').textContent, `思考·${labels[strength]}`);
    const { send } = transport(ui);
    assert.equal((await send()).thinking_strength, strength);
  });
}

test('no selection stays medium without persisting any default; default order is unchanged', t => {
  const ui = mount(t);
  ui.refresh();
  assert.equal(ui.value, 'medium');
  for (const [supported, expected] of [
    [['high', 'medium', 'adaptive'], 'adaptive'], [['high', 'low'], 'high'],
    [['low', 'enabled'], 'low'], [['enabled'], 'enabled'], [['xhigh', 'max'], null], [[], null],
  ]) {
    ui.render({ modelConfigSnapshot: { ...config(), model_thinking_strengths: { 'provider/test-model': supported } } });
    assert.equal(ui.value, expected);
  }
  assert.deepEqual(ui.saved(), {});
});

test('full model including owner, conversation, user and API address are independent', t => {
  const ui = mount(t);
  ui.choose('high');
  ui.model(OTHER_OWNER);
  assert.equal(ui.value, 'medium');
  ui.choose('xhigh');
  ui.model(OTHER_MODEL);
  assert.equal(ui.value, 'medium');
  ui.choose('max');
  ui.model(MODEL);
  assert.equal(ui.value, 'high');
  ui.conversation('fixture-conversation-b');
  assert.equal(ui.value, 'medium');
  ui.choose('low');
  ui.conversation('fixture-conversation-a');
  assert.equal(ui.value, 'high');
  ui.render({ user: { id: 'fixture-user-b' } });
  assert.equal(ui.value, 'medium');
  ui.choose('max');
  ui.render({ user: { id: 'fixture-user-a' } });
  assert.equal(ui.value, 'high');
  for (const apiBase of ['/another-api', 'https://other-service.invalid/api']) {
    ui.render({ apiBase });
    assert.equal(ui.value, 'medium');
    ui.choose('xhigh');
  }
  ui.render({ apiBase: '/api' });
  ui.refresh();
  assert.equal(ui.value, 'high');
  assert.equal(Object.keys(ui.saved()).length, 7);
});

test('async empty catalog, missing entries and stale conversation data cannot erase a preference', t => {
  const ui = mount(t);
  ui.choose('max');
  const saved = ui.saved();
  ui.render({ modelConfigSnapshot: {} });
  ui.refresh();
  assert.equal(ui.value, null);
  ui.render({ modelConfigSnapshot: { ...config(), model_thinking_strengths: {} } });
  assert.equal(ui.value, 'max');
  ui.render({ modelConfigSnapshot: config() });
  assert.equal(ui.value, 'max');
  ui.render({ conversationId: 'fixture-conversation-b' });
  assert.equal(ui.value, 'medium');
  ui.conversation('fixture-conversation-a');
  assert.equal(ui.value, 'max');
  assert.deepEqual(ui.saved(), saved);
});

test('explicit unsupported capabilities use a legal fallback without overwriting either model', async t => {
  const ui = mount(t);
  ui.choose('max');
  ui.model(OTHER_MODEL);
  ui.choose('xhigh');
  ui.model(MODEL);
  const saved = ui.saved();
  ui.render({ modelConfigSnapshot: { ...config(), model_thinking_strengths: { 'provider/test-model': ['low', 'medium'] } } });
  assert.equal(ui.value, 'medium');
  assert.equal((await transport(ui).send()).thinking_strength, 'medium');
  ui.render({ modelConfigSnapshot: { ...config(), model_thinking_strengths: { 'provider/test-model': [] } } });
  assert.equal(ui.value, null);
  assert.equal((await transport(ui).send()).thinking_strength, undefined);
  assert.deepEqual(ui.saved(), saved);
  ui.render({ modelConfigSnapshot: config() });
  ui.refresh();
  assert.equal(ui.value, 'max');
  ui.model(OTHER_MODEL);
  assert.equal(ui.value, 'xhigh');
});

test('actual create/send adopts explicit draft preferences before navigation, without seeding future chats', async t => {
  const ui = mount(t);
  ui.render({ conversationId: undefined, conversation: null });
  ui.choose('xhigh');
  assert.deepEqual(ui.saved(), {});
  const request = await transport(ui, { draft: true }).send();
  assert.equal(request.thinking_strength, 'xhigh');
  assert.equal(ui.value, 'xhigh');
  ui.refresh();
  assert.equal(ui.value, 'xhigh');
  assert.equal(Object.keys(ui.saved()).length, 1);
  assert.ok(Object.keys(ui.saved())[0].includes('fixture-created'));
  ui.render({ conversationId: undefined, conversation: null });
  assert.equal(ui.value, 'medium');
  ui.choose('max');
  ui.conversation('fixture-conversation-b');
  ui.render({ conversationId: undefined, conversation: null });
  assert.equal(ui.value, 'medium', 'opening an existing conversation discards the old draft');
});

test('default-only draft creation does not create a stored preference', async t => {
  const ui = mount(t);
  ui.render({ conversationId: undefined, conversation: null });
  assert.equal((await transport(ui, { draft: true }).send()).thinking_strength, 'medium');
  assert.deepEqual(ui.saved(), {});
});

test('draft adoption preserves each model and the latest choice while the first request stays frozen', async t => {
  const ui = mount(t);
  ui.render({ conversationId: undefined, conversation: null });
  ui.choose('high');
  ui.render({ modelConfigSnapshot: { ...config(), selected_model: OTHER_OWNER } });
  ui.choose('xhigh');
  ui.render({ modelConfigSnapshot: config() });
  assert.equal(ui.value, 'high');
  const tx = transport(ui, { draft: true });
  const fetch = tx.scope.fetch;
  let finishCreation;
  tx.scope.fetch = (url, options) => url === '/api/conversations'
    ? new Promise(resolve => { finishCreation = resolve; }) : fetch(url, options);
  const pending = tx.send();
  ui.choose('max');
  finishCreation({ ok: true, json: async () => ({ id: 'fixture-created', model: MODEL }) });
  assert.equal((await pending).thinking_strength, 'high');
  assert.equal(ui.value, 'max');
  ui.refresh();
  assert.equal(ui.value, 'max');
  ui.model(OTHER_OWNER);
  assert.equal(ui.value, 'xhigh');
});

test('a pending creation keeps its original identity when the active account changes', t => {
  const ui = mount(t);
  ui.render({ conversationId: undefined, conversation: null });
  ui.choose('high');
  const adopt = ui.window.selection.adoptDraftThinkingStrength;
  ui.render({ user: { id: 'fixture-user-b' } });
  assert.equal(ui.value, 'medium');
  adopt('fixture-created');
  ui.conversation('fixture-created');
  assert.equal(ui.value, 'medium');
  ui.render({ user: { id: 'fixture-user-a' } });
  assert.equal(ui.value, 'high');
});

test('absent/invalid identity never writes a global preference or transfers choices to a login', t => {
  const ui = mount(t);
  for (const patch of [{ authenticated: false }, { authenticated: true, user: null }, { user: { id: '' } }]) {
    ui.render(patch);
    ui.choose('high');
    assert.equal(ui.value, 'high');
    assert.deepEqual(ui.saved(), {});
  }
  ui.render({ user: { id: 'fixture-user-b' } });
  assert.equal(ui.value, 'medium');
});

test('denied reads/writes, malformed values and quota failures keep the selection usable', async t => {
  const ui = mount(t);
  ui.choose('high');
  const key = Object.keys(ui.saved())[0];
  ui.window.localStorage.setItem(key, '{bad value');
  ui.refresh();
  assert.equal(ui.value, 'medium');
  const storage = ui.window.localStorage;
  Object.defineProperty(ui.window, 'localStorage', { configurable: true, get() { throw new Error('denied'); } });
  ui.refresh();
  ui.choose('max');
  assert.equal(ui.value, 'max');
  ui.model(OTHER_MODEL);
  ui.model(MODEL);
  assert.equal(ui.value, 'max');
  Object.defineProperty(ui.window, 'localStorage', { configurable: true, value: storage });
  const originalSet = ui.window.Storage.prototype.setItem;
  ui.window.Storage.prototype.setItem = function (name, value) {
    if (name.startsWith('flops_thinking_strength:')) throw new Error('quota');
    return originalSet.call(this, name, value);
  };
  ui.choose('xhigh');
  assert.equal((await transport(ui).send()).thinking_strength, 'xhigh');
});

test('regenerate, durable retry and frozen queued overrides do not follow a later Picker choice', async t => {
  const ui = mount(t);
  ui.choose('high');
  ui.refresh();
  const request = createRegenerateRequest({ convId: 'fixture-conversation-a', afterUserIndex: 0, thinkingStrength: ui.value });
  const tx = transport(ui);
  await tx.send();
  ui.choose('max');
  tx.scope.thinkingStrength = ui.value;
  assert.equal(regenerateRequestBody(request, true).thinking_strength, 'high');
  const frozen = tx.outbox.list('/api:fixture-conversation-a')[0];
  assert.equal(frozen.payload.thinking_strength, 'high');
  vm.runInContext(`globalThis.retry = ${code(declarations.get('retryPendingInput').init.arguments[0])}`, tx.scope);
  tx.scope.conversationRef = { current: tx.scope.conversation };
  tx.scope.fetchSendQueue = async () => {};
  await tx.scope.retry({ id: frozen.id });
  assert.equal(tx.sent.at(-1).body.thinking_strength, 'high');
  assert.equal(tx.outbox.list('/api:fixture-conversation-a').length, 0);
  assert.equal((await tx.send({ thinkingStrength: 'xhigh' })).thinking_strength, 'xhigh');
  assert.equal((await tx.send({ thinkingStrength: null })).thinking_strength, undefined);
  assert.equal((await tx.send({ thinkingStrength: undefined })).thinking_strength, undefined);
  assert.equal((await tx.send()).thinking_strength, 'max');
});


test('declared Codex ultra survives reload and remains scoped to the full owner model', t => {
  const ui = mount(t);
  const codex = 'owner-a:codex/fixture';
  const other = 'owner-b:codex/fixture';
  const cfg = { selected_model: codex, available_models: { Codex: codex, Other: other },
    model_thinking_strengths: { 'codex/fixture': ['low', 'high', 'ultra'] } };
  ui.render({ conversation: { id: 'fixture-conversation-a', model: codex }, modelConfigSnapshot: cfg });
  ui.choose('ultra');
  assert.equal(ui.value, 'ultra');
  ui.refresh();
  assert.equal(ui.value, 'ultra');
  ui.model(other);
  assert.notEqual(ui.value, 'ultra');
  ui.model(codex);
  assert.equal(ui.value, 'ultra');
  ui.render({ modelConfigSnapshot: { ...cfg, model_thinking_strengths: { 'codex/fixture': ['low', 'high'] } } });
  assert.notEqual(ui.value, 'ultra');
});

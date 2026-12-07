import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import { resolveRegenerateAnchor } from '../src/utils/regenerateRequest.mjs';
const require = createRequire(import.meta.url);
const { parse } = require('@babel/parser');
const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const web = existsSync(resolve(root, 'src/pages/Chat.jsx'));
const list = readFileSync(resolve(root, 'src/components/VirtualMessageList.jsx'), 'utf8');
const bubble = readFileSync(resolve(root, 'src/flops-chat-ui/UserMessageBubbleRow.jsx'), 'utf8');
const loadHelper = async file => import(`data:text/javascript,${encodeURIComponent(readFileSync(resolve(root, 'src/flops-chat-ui', file), 'utf8'))}`);
const edits = await loadHelper('userMessageEditUtils.js');
const refs = await loadHelper('flopsRefsState.js');
const turnBoundary = await loadHelper('utils/assistantTurnBoundary.js');
function named(source, name) {
  let found;
  function visit(n) {
    if (!n || typeof n !== 'object') return;
    if (n.type === 'FunctionDeclaration' && n.id?.name === name) found = n;
    for (const child of Object.values(n)) {
      if (Array.isArray(child)) child.forEach(visit); else if (child && typeof child === 'object') visit(child);
    }
  }
  visit(parse(source, { sourceType: 'module', plugins: ['jsx'] }));
  assert.ok(found, name); return source.slice(found.start, found.end);
}
function compile(code) {
  return web ? require('esbuild').transformSync(code, { loader: 'jsx', jsxFactory: 'h', jsxFragment: 'Fragment' }).code
    : require('@babel/core').transformSync(code, { configFile: false, babelrc: false,
      plugins: [[require('@babel/plugin-transform-react-jsx'), { pragma: 'h', pragmaFrag: 'Fragment' }]] }).code;
}
function fixture(messages, flags = {}) {
  const events = [];
  const noop = () => {};
  const scope = {
    ...edits, ...refs, ...turnBoundary, resolveRegenerateAnchor, messages, userCountBefore: [0, 1],
    activeRunContinuesTurn: null,
    lastAssistantUsageDisplay: { segmentTiny: '', segmentUsageHoverBase: '' },
    conversationId: 'test-availability', loading: false, streaming: false, conversationFetchLoading: false,
    lastAssistantMessageIndex: messages.length - 1, canContinueAgentTail: true,
    requestContinueAgent: () => events.push('continue'), requestRegenerate: (...args) => events.push(['regenerate', ...args]),
    editingUserAfterIndex: null, setEditingUserAfterIndex: v => events.push(['edit', v]),
    onEditComposerBridgeReady: noop, onEditComposerBridgeClear: noop, openMenuAt: noop,
    userMessageRegenDisabled: false, UserMessageBubbleRow: 'UserMessageBubbleRow', MiniSlateComposer: 'Editor',
    MarkdownContent: 'MarkdownContent', AssistantMarkdownWithRefs: 'MarkdownContent', ContextCompressDivider: 'Divider', Fragment: 'Fragment',
    contextCompressPlacement: null, showTokenUsageInChat: false, usageByAssistantIdx: {},
    mergeStreamIntoLastAssistant: false, streamingFromResume: false, assistantBubbleName: 'Flops',
    handleStopLiveVoice: noop, voicePlayback: {}, conversation: {}, onShowMessageDetails: null,
    onActivateCowriterFromDoc: noop, streamBlocksForRender: [],
    renderBlock: (...args) => { const opts = args.find(v => v && typeof v === 'object' && 'continueAgentDisabled' in v); return opts ? { tag: 'block-actions', props: opts, children: [] } : null; },
    h: (tag, props, ...children) => ({ tag, props: props || {}, children }),
    useState: value => [value, noop], useCallback: fn => fn, useEffect: noop, useLayoutEffect: noop,
    useRef: initial => ({ current: initial }),
    useConversationReferencesApi: noop, useConversationReferencePaste: noop,
    extractUserMessageImages: () => [], userMessageHasNonImageContent: () => true,
    UserMessageContent: 'Content', UserMessageImages: 'Images',
    formatMessageTime: x => x, normalizeFlopsRefForMap: x => x, console, ...flags,
  };
  vm.createContext(scope);
  for (const name of ['renderUserAtIdx', 'renderAssistantAtIdx', 'renderVRow'])
    vm.runInContext(compile(`globalThis.${name} = (${named(list, name)});`), scope);
  for (const name of ['CopyIcon', 'PencilIcon', 'CopiedCheckIcon', 'UserMessageBubbleRow'])
    vm.runInContext(compile(`globalThis.${name === 'UserMessageBubbleRow' ? 'renderBubble' : name} = (${named(bubble, name)});`), scope);
  return { scope, events };
}
function nodes(tree) {
  if (!tree || typeof tree !== 'object') return [];
  return [tree, ...(tree.children || []).flat(Infinity).flatMap(nodes)];
}
function pencil(scope, props) {
  return nodes(scope.renderBubble(props)).find(n => n.props['aria-label'] === '编辑并重新生成');
}
for (const mid of [null, 'stored-user']) {
  test(`${web ? 'Web' : 'Desktop'}: opening edit is independent of anchor ${mid}`, () => {
    const { scope, events } = fixture([{ role: 'user', _msg_id: mid, content: 'yes' }]);
    const props = scope.renderUserAtIdx(0).props;
    assert.equal(props.editDisabled, false);
    assert.equal(props.regenDisabled, !mid);
    const button = pencil(scope, props);
    assert.equal(button.props.disabled, false); button.props.onClick();
    assert.deepEqual(events, [['edit', 0]]);
    const empty = nodes(scope.renderVRow({ k: 'no-reply', i: 0 })).find(n => n.tag === 'MarkdownContent');
    assert.equal(empty.props.regenerateDisabled, !mid);
  });
}
for (const flag of ['loading', 'streaming', 'conversationFetchLoading']) {
  test(`${flag} disables editing independently of target identity`, () => {
    const { scope, events } = fixture([{ role: 'user', content: 'hi', _msg_id: 'u' }], { [flag]: true });
    const button = pencil(scope, scope.renderUserAtIdx(0).props);
    assert.equal(button.props.disabled, true); button.props.onClick(); assert.deepEqual(events, []);
  });
}
test('content and locked-reference restrictions still prevent editing', () => {
  for (const message of [{ content: null }, { content: 'hi', metadata: { flops_refs_decryption_error: true } }]) {
    const { scope } = fixture([{ role: 'user', _msg_id: 'u', ...message }]);
    assert.equal(pencil(scope, scope.renderUserAtIdx(0).props).props.disabled, true);
  }
});
test('missing identity keeps the draft open even when Enter invokes onSend directly', () => {
  const { scope, events } = fixture([{ role: 'user', content: 'hi' }]);
  const props = { ...scope.renderUserAtIdx(0).props, editingActive: true };
  const tree = nodes(scope.renderBubble(props));
  const editor = tree.find(n => n.tag === 'Editor');
  assert.equal(editor.props.disabled, false);
  assert.equal(tree.find(n => n.props.className?.includes('btn-primary')).props.disabled, true);
  editor.props.onSend(); assert.deepEqual(events, []);
  assert.ok(tree.find(n => n.props.role === 'status'));
});
for (const blocks of [[], [{ type: 'tool', tool_name: 'fixture', status: 'completed' }], [{ type: 'text', content: 'partial' }]]) {
  test(`continuation needs no regenerate anchor: ${blocks[0]?.type || 'plain'} rendering`, () => {
    const { scope } = fixture([{ role: 'assistant', content: 'partial', blocks }]);
    const rendered = nodes(scope.renderAssistantAtIdx(0));
    const actions = rendered.filter(n => n.props.showContinueAgentButton || n.props['aria-label'] === '继续生成');
    assert.ok(actions.length > 0);
    for (const n of actions) assert.equal(n.props.continueAgentDisabled ?? n.props.disabled, false);
    const regens = rendered.filter(n => n.props['aria-label'] === '重新回答');
    assert.equal(regens.length, 0);
  });
}
test('busy continuation and regeneration remain disabled with a valid target', () => {
  const { scope } = fixture([{ role: 'assistant', _msg_id: 'a', content: 'partial', blocks: [] }], { loading: true });
  const actions = nodes(scope.renderAssistantAtIdx(0)).find(n => n.tag === 'MarkdownContent');
  assert.equal(actions.props.regenerateDisabled, true);
  assert.equal(actions.props.continueAgentDisabled, true);
});

test('sending an editable anchored message preserves attachments and uses its identity', () => {
  const attachment = { type: 'flops_attachment', url: 'https://test.invalid/file.pdf', filename: 'file.pdf' };
  const content = [{ type: 'text', text: 'old' }, attachment];
  const composer = { getText: () => 'edited', getRefKeys: () => [], hasPendingRefs: () => false };
  const { scope, events } = fixture([{ role: 'user', _msg_id: 'u', content }], {
    useRef: initial => ({ current: initial === null ? composer : initial }),
  });
  const props = { ...scope.renderUserAtIdx(0).props, editingActive: true };
  const send = nodes(scope.renderBubble(props)).find(n => n.props.className?.includes('btn-primary'));
  assert.equal(send.props.disabled, false); send.props.onClick();
  const sent = JSON.parse(JSON.stringify(events.find(e => e[0] === 'regenerate')));
  assert.deepEqual(sent[1], { userMessageId: 'u' });
  assert.deepEqual(sent[2].message, [{ type: 'text', text: 'edited' }, attachment]);
});

test('editing an injection cannot submit its preceding reply as the edit target', () => {
  const { scope } = fixture([{ role: 'assistant', _msg_id: 'reply', content: 'old reply' },
    { role: 'user', _msg_id: 'injected-user', arrival: 'injection', content: 'hi' }]);
  scope.userCountBefore = [0, 0, 0];
  const props = scope.renderUserAtIdx(1).props;
  assert.equal(props.editDisabled, false);
  assert.equal(pencil(scope, props).props.disabled, false);
  assert.equal(props.regenDisabled, true);
});

test('background trigger keeps prior completed replies standard end toolbar on Web while next run streams', () => {
  const messages = [
    { role: 'user', _msg_id: 'u1', content: 'start' },
    {
      role: 'assistant',
      _msg_id: 'a1',
      run_id: 'r1',
      content: 'Launched subagent',
      blocks: [
        { type: 'text', content: 'Launched subagent' },
        { type: 'tool', tool_name: 'subagent_create', status: 'completed' },
      ],
    },
    { role: 'task_event', _msg_id: 'te1', arrival: 'trigger', task_event: { kind: 'subagent_done', notification_id: 'sa1' }, content: 'done' },
    {
      role: 'assistant',
      _msg_id: 'a2',
      run_id: 'r2',
      content: 'Second completed reply',
      blocks: [{ type: 'text', content: 'Second completed reply' }],
    },
    { role: 'task_event', _msg_id: 'te2', arrival: 'trigger', task_event: { kind: 'external_wait', phase: 'registered', notification_id: 'xw1' }, content: 'queued' },
  ];
  const { scope } = fixture(messages, {
    lastAssistantMessageIndex: 3,
    loading: true,
    streaming: true,
    streamingFromResume: true,
    canContinueAgentTail: false,
    activeRunContinuesTurn: false,
    lastAssistantUsageDisplay: { segmentTiny: '', segmentUsageHoverBase: '' },
  });
  const reply1 = nodes(scope.renderAssistantAtIdx(1)).find(n => n.tag === 'MarkdownContent');
  assert.ok(reply1, 'tool-ending completed reply must render standard MarkdownContent toolbar');
  assert.equal(reply1.props.showCopyButton, true);
  assert.equal(reply1.props.copyTextOverride, 'Launched subagent');
  assert.equal(reply1.props.showRegenerateButton, true);

  const reply2 = nodes(scope.renderAssistantAtIdx(3)).find(n => n.tag === 'block-actions');
  assert.ok(reply2, 'text-ending completed reply before external_wait must keep standard end toolbar');
  assert.equal(reply2.props.showCopyButton, true);
  assert.equal(reply2.props.showRegenerateButton, true);
});

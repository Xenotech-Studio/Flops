import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import {
  buildConversationGetUrlWithOptions,
  shouldUseMarkReadFalseForRefetch,
  applyInboxUnreadToWebHold,
  applyInboxSnapshotToWebHold,
} from '../src/utils/manualUnreadHold.js';
import * as awaitingUserState from '../src/utils/awaitingUserState.js';

const require = createRequire(import.meta.url);

function createHookHarness() {
  const states = [];
  const refs = [];
  let sIdx = 0;
  let rIdx = 0;
  const ReactMock = {
    Fragment: Symbol.for('react.fragment'),
    createElement(type, props, ...children) {
      const flat = children.flat(Infinity).filter((c) => c !== null && c !== undefined && typeof c !== 'boolean');
      return { type, props: { ...(props || {}), children: flat.length <= 1 ? flat[0] : flat } };
    },
    useState(init) {
      const i = sIdx++;
      if (!(i in states)) states[i] = typeof init === 'function' ? init() : init;
      const setter = (val) => {
        states[i] = typeof val === 'function' ? val(states[i]) : val;
      };
      return [states[i], setter];
    },
    useRef(init) {
      const i = rIdx++;
      if (!(i in refs)) refs[i] = { current: init };
      return refs[i];
    },
    useCallback(fn) {
      return fn;
    },
    useMemo(fn) {
      return fn();
    },
    useEffect() {},
    useLayoutEffect() {},
  };
  return {
    ReactMock,
    render(Component, props) {
      sIdx = 0;
      rIdx = 0;
      return Component(props);
    },
  };
}

function collectElements(node, pred, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (Array.isArray(node)) {
    for (const item of node) collectElements(item, pred, out);
    return out;
  }
  if (pred(node)) out.push(node);
  const children = node.props?.children;
  if (children !== undefined) collectElements(children, pred, out);
  return out;
}

function textOf(node) {
  if (node == null || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(textOf).join('');
  if (typeof node === 'object' && node.props) return textOf(node.props.children);
  return '';
}

test('Web buildConversationGetUrlWithOptions preserves default mark_read=true and supports markRead=false', () => {
  assert.equal(
    buildConversationGetUrlWithOptions('/api', 'conv_1', 60),
    '/api/conversations/conv_1?messages_limit=60',
  );
  assert.equal(
    buildConversationGetUrlWithOptions('/api', 'conv_1', 60, { markRead: true }),
    '/api/conversations/conv_1?messages_limit=60',
  );
  assert.equal(
    buildConversationGetUrlWithOptions('/api', 'conv_1', 60, { markRead: false }),
    '/api/conversations/conv_1?messages_limit=60&mark_read=false',
  );
});

test('Web manual unread hold protects active conversation across live SSE and reconnect snapshot', () => {
  let hold = new Set();
  hold = applyInboxUnreadToWebHold(
    hold,
    { conversationId: 'c1', unread: true, reason: 'manual' },
    'c1',
  );
  assert.equal(hold.has('c1'), true);
  assert.equal(shouldUseMarkReadFalseForRefetch('c1', hold), true);
  assert.equal(shouldUseMarkReadFalseForRefetch('c1', hold, { markRead: true }), false);

  hold = applyInboxUnreadToWebHold(hold, { conversationId: 'c1', unread: false }, 'c1');
  assert.equal(hold.has('c1'), false);
  assert.equal(shouldUseMarkReadFalseForRefetch('c1', hold), false);

  hold = applyInboxUnreadToWebHold(hold, { conversationId: 'c1', unread: true }, 'c1');
  assert.equal(hold.has('c1'), false);

  const reconnected = applyInboxSnapshotToWebHold(new Set(), { c1: true, c2: true }, { c1: true }, 'c1');
  assert.equal(reconnected.has('c1'), true);
  assert.equal(shouldUseMarkReadFalseForRefetch('c1', reconnected), true);

  const cleared = applyInboxSnapshotToWebHold(reconnected, { c2: true }, {}, 'c1');
  assert.equal(cleared.has('c1'), false);
});

test('Real ConversationHeaderMenu component opens on click, invokes onMarkUnread, and hides when absent', async () => {
  const esbuild = require('esbuild');
  const menuPath = path.resolve(process.cwd(), 'src/components/ConversationHeaderMenu.jsx');
  const built = await esbuild.build({
    entryPoints: [menuPath],
    bundle: true,
    write: false,
    format: 'cjs',
    jsx: 'transform',
    jsxFactory: 'React.createElement',
    jsxFragment: 'React.Fragment',
    external: ['react', 'lucide-react'],
    plugins: [
      {
        name: 'stub-css',
        setup(build) {
          build.onResolve({ filter: /\.css$/ }, () => ({ path: 'stub.css', namespace: 'stub' }));
          build.onLoad({ filter: /.*/, namespace: 'stub' }, () => ({ contents: '', loader: 'js' }));
        },
      },
    ],
  });

  const harness = createHookHarness();
  const fakeRequire = (spec) => {
    if (spec === 'react') return { __esModule: true, default: harness.ReactMock, ...harness.ReactMock };
    if (spec === 'lucide-react') {
      return new Proxy({}, { get: (_t, prop) => (p) => ({ type: `Icon:${String(prop)}`, props: p }) });
    }
    return require(spec);
  };

  const mod = { exports: {} };
  const fn = new Function('require', 'module', 'exports', 'React', built.outputFiles[0].text);
  fn(fakeRequire, mod, mod.exports, harness.ReactMock);
  const ConversationHeaderMenu = mod.exports.default;

  let markCalls = 0;
  const props = {
    conversation: { id: 'c1', encrypted: true },
    hasKUser: true,
    onOpenInfo: () => {},
    onMarkUnread: () => { markCalls += 1; },
    onOpenDiag: () => {},
  };

  // Closed initially -> click trigger -> menu opens with 标为未读 -> click invokes onMarkUnread & closes
  let tree = harness.render(ConversationHeaderMenu, props);
  assert.equal(collectElements(tree, (el) => el.props?.role === 'menu').length, 0);
  const trigger = collectElements(tree, (el) => el.type === 'button' && el.props?.['aria-haspopup'] === 'menu')[0];
  assert.ok(trigger, 'header menu trigger button must render');

  trigger.props.onClick();
  tree = harness.render(ConversationHeaderMenu, props);
  const markBtn = collectElements(
    tree,
    (el) => el.type === 'button' && el.props?.role === 'menuitem' && textOf(el).includes('标为未读'),
  )[0];
  assert.ok(markBtn, '标为未读 button must render when menu opens');

  markBtn.props.onClick();
  assert.equal(markCalls, 1);
  tree = harness.render(ConversationHeaderMenu, props);
  assert.equal(collectElements(tree, (el) => el.props?.role === 'menu').length, 0);

  // Absent onMarkUnread (unread/running): menu opens without 标为未读
  const h2 = createHookHarness();
  const mod2 = { exports: {} };
  fn((spec) => (spec === 'react' ? { __esModule: true, default: h2.ReactMock, ...h2.ReactMock } : fakeRequire(spec)), mod2, mod2.exports, h2.ReactMock);
  const HeaderMenu2 = mod2.exports.default;
  const propsNoAction = { ...props, onMarkUnread: undefined };
  let t2 = h2.render(HeaderMenu2, propsNoAction);
  collectElements(t2, (el) => el.type === 'button' && el.props?.['aria-haspopup'] === 'menu')[0].props.onClick();
  t2 = h2.render(HeaderMenu2, propsNoAction);
  assert.equal(
    collectElements(t2, (el) => el.type === 'button' && el.props?.role === 'menuitem' && textOf(el).includes('标为未读')).length,
    0,
  );
});

test('Real ConversationList.jsx right-click menu invokes onMarkConversationUnread and hides on unread/running', async () => {
  const esbuild = require('esbuild');
  const listPath = path.resolve(process.cwd(), 'src/components/ConversationList.jsx');
  const built = await esbuild.build({
    entryPoints: [listPath],
    bundle: false,
    write: false,
    format: 'cjs',
    jsx: 'transform',
    jsxFactory: 'React.createElement',
    jsxFragment: 'React.Fragment',
  });

  const harness = createHookHarness();
  const seedConvs = [
    { id: 'c1', title: 'Alpha Conv', updated_at: '2026-12-07T00:00:00Z', chat_v2_unread: false, chat_v2_running: false },
    { id: 'c2', title: 'Unread Conv', updated_at: '2026-12-06T00:00:00Z', chat_v2_unread: true, chat_v2_running: false },
    { id: 'c3', title: 'Running Conv', updated_at: '2026-12-05T00:00:00Z', chat_v2_unread: false, chat_v2_running: true },
  ];
  const listeners = new Map();
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  globalThis.document = { body: {}, addEventListener() {}, removeEventListener() {} };
  globalThis.window = {
    innerWidth: 1280,
    innerHeight: 800,
    addEventListener(type, fn) { listeners.set(type, fn); },
    removeEventListener(type) { listeners.delete(type); },
    dispatchEvent() {},
    open() {},
  };

  // Patch useEffect in harness to run the flops-manual-unread-optimistic listener registration
  const effectCleanups = [];
  harness.ReactMock.useEffect = (fn, deps) => {
    // Only run the optimistic event listener registration effect (deps === [])
    if (Array.isArray(deps) && deps.length === 0 && String(fn).includes('flops-manual-unread-optimistic')) {
      const cleanup = fn();
      if (typeof cleanup === 'function') effectCleanups.push(cleanup);
    }
  };

  const DummyComp = () => null;
  const fakeRequire = (spec) => {
    if (spec === 'react') return { __esModule: true, default: harness.ReactMock, ...harness.ReactMock };
    if (spec === 'react-dom') return { createPortal: (node) => node };
    if (spec === 'react-router-dom') return { useNavigate: () => () => {} };
    if (spec === '@tanstack/react-virtual') {
      return {
        useVirtualizer: ({ count }) => ({
          getTotalSize: () => count * 44,
          getVirtualItems: () => Array.from({ length: count }, (_, index) => ({ index, key: index, start: index * 44, size: 44 })),
          measureElement: () => {},
        }),
      };
    }
    if (spec === 'lucide-react') {
      return new Proxy({}, { get: (_t, prop) => (p) => ({ type: `Icon:${String(prop)}`, props: p }) });
    }
    if (spec === '../userSystem/app/index.js') {
      return {
        useAuthContext: () => ({
          authenticated: true,
          getAuthHeaders: () => ({ Authorization: 'Bearer tok' }),
          user: { id: 'u1' },
        }),
      };
    }
    if (spec === '../context/DisplaySettingsContext.jsx') return { useDisplaySettings: () => ({ timeZone: 'UTC' }) };
    if (spec === '../utils/awaitingUserState.js') return awaitingUserState;
    if (spec === '../utils/sidebarSnapshotCache.js') {
      return {
        readSidebarSnapshot: () => ({ conversations: seedConvs, projects: [], foldersByProject: {} }),
        writeSidebarConversations: () => {},
        writeSidebarProjects: () => {},
        writeSidebarFoldersByProject: () => {},
        conversationListFingerprint: () => 'fp',
        projectListFingerprint: () => 'fp',
        foldersByProjectFingerprint: () => 'fp',
      };
    }
    if (spec === '../utils/conversationArchiveStorage.js') {
      return { getArchivedConversationIds: () => new Set(), setArchivedConversationIds: () => {} };
    }
    if (spec === '../utils/flowtaskSidebarStorage.js') {
      return {
        getExpandedFlowtaskProjectIds: () => new Set(),
        setExpandedFlowtaskProjectIds: () => {},
        getProjectArchivedExpandedIds: () => new Set(),
        setProjectArchivedExpandedIds: () => {},
        getGlobalArchivedSectionExpanded: () => false,
        setGlobalArchivedSectionExpanded: () => {},
        getExpandedFlowtaskFolderIds: () => new Set(),
        setExpandedFlowtaskFolderIds: () => {},
      };
    }
    if (spec === '../utils/convTitleDecrypt.js') {
      return { decryptConvListTitles: (x) => x, notifyKConvCacheUpdated: () => {}, KCONV_CACHE_UPDATED_EVENT: 'kconv' };
    }
    if (spec === '../utils/subagentAccessEvents.js') {
      return { CONVERSATION_ACCESS_REQUEST_EVENT: 'a', CONVERSATION_TITLES_REQUEST_EVENT: 'b', SUBAGENT_CHILD_SPAWNED_EVENT: 'c' };
    }
    if (spec === '../flops-chat-ui') return { autoMintPreMintChildren: async () => 0, base64ToBytes: () => new Uint8Array() };
    if (spec === '../flops-chat-ui/backgroundTasks.js') return { reduceBackgroundTasks: (p) => p };
    if (spec === '../utils/clientInstance.js') return { getFlopsClientInstanceId: () => 'inst', withClientInstanceHeader: (h) => h };
    if (spec === '../utils/userTime.js') return { formatUserDateTime: () => 'now', userInstantEpoch: () => 0 };
    if (spec === '../utils/conversationTimeSort.js') return { filterAndSortArchivedByUpdatedAtDesc: () => [] };
    if (spec === './sidebarRowsModel.js') {
      return {
        buildSidebarRows: ({ conversations }) =>
          (conversations || []).map((conv) => ({ type: 'conversation', key: `conv:${conv.id}`, conv, archived: false })),
      };
    }
    if (spec.endsWith('.css')) return {};
    return { __esModule: true, default: DummyComp };
  };

  try {
    const mod = { exports: {} };
    const fn = new Function('require', 'module', 'exports', 'React', built.outputFiles[0].text);
    fn(fakeRequire, mod, mod.exports, harness.ReactMock);
    const ConversationList = mod.exports.default;

    const marked = [];
    const clearedActive = [];
    const props = {
      activeConversationId: 'c1',
      onMarkConversationUnread: (id) => marked.push(id),
      onClearActiveUnread: (id) => clearedActive.push(id),
      onNewChat: () => {},
    };

    // 1. Right-click read idle row c1 -> menu opens with 标为未读 -> click calls onMarkConversationUnread('c1')
    let tree = harness.render(ConversationList, props);
    const rowC1 = collectElements(tree, (el) => typeof el.props?.onContextMenu === 'function' && textOf(el).includes('Alpha Conv'))[0];
    assert.ok(rowC1, 'row for Alpha Conv (c1) must render with onContextMenu');

    let prevented = false;
    rowC1.props.onContextMenu({ preventDefault() { prevented = true; }, stopPropagation() {}, clientX: 80, clientY: 140 });
    assert.equal(prevented, true);

    tree = harness.render(ConversationList, props);
    const markBtn = collectElements(
      tree,
      (el) => el.type === 'button' && el.props?.role === 'menuitem' && textOf(el).includes('标为未读'),
    )[0];
    assert.ok(markBtn, '标为未读 must appear in Web sidebar right-click menu');

    markBtn.props.onClick();
    assert.deepEqual(marked, ['c1']);

    // 2. Simulate optimistic unread event on c1 -> right-clicking c1 hides 标为未读,
    //    and explicitly re-clicking active unread row c1 invokes onClearActiveUnread('c1')
    const optListener = listeners.get('flops-manual-unread-optimistic');
    assert.equal(typeof optListener, 'function');
    optListener({ detail: { conversationId: 'c1', unread: true } });

    tree = harness.render(ConversationList, props);
    const rowC1Unread = collectElements(tree, (el) => typeof el.props?.onContextMenu === 'function' && textOf(el).includes('Alpha Conv'))[0];
    rowC1Unread.props.onContextMenu({ preventDefault() {}, stopPropagation() {}, clientX: 80, clientY: 140 });
    tree = harness.render(ConversationList, props);
    assert.equal(
      collectElements(tree, (el) => el.type === 'button' && el.props?.role === 'menuitem' && textOf(el).includes('标为未读')).length,
      0,
      '标为未读 must be hidden after conversation becomes unread',
    );

    // Re-click active unread row c1 -> triggers onClearActiveUnread('c1')
    rowC1Unread.props.onClick({ metaKey: false, ctrlKey: false, shiftKey: false, altKey: false });
    assert.deepEqual(clearedActive, ['c1']);
  } finally {
    for (const c of effectCleanups) c();
    globalThis.document = origDoc;
    globalThis.window = origWin;
  }
});

test('Web menus and Chat wiring handle snapshot reconnect before flopsInboxReconnected', () => {
  const root = process.cwd();
  const convList = fs.readFileSync(path.join(root, 'src/components/ConversationList.jsx'), 'utf8');
  const chat = fs.readFileSync(path.join(root, 'src/pages/Chat.jsx'), 'utf8');

  assert.ok(
    convList.indexOf('onInboxUnreadSnapshotRef.current?.(nextUnread, nextManualUnread)') <
      convList.indexOf("window.dispatchEvent(new Event('flopsInboxReconnected'))"),
    'onInboxUnreadSnapshot must run before flopsInboxReconnected dispatch',
  );
  assert.match(chat, /applyInboxSnapshotToWebHold/);
  assert.match(chat, /onInboxUnreadSnapshot=\{handleInboxUnreadSnapshot\}/);
});

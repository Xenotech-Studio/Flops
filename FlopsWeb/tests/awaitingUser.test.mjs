import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import { createRequire } from 'node:module';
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

function findRowByTitle(tree, title) {
  return collectElements(
    tree,
    (el) => typeof el.props?.className === 'string'
      && el.props.className.includes('conversation-item')
      && textOf(el).includes(title),
  )[0];
}

function hasClass(node, cls) {
  return collectElements(
    node,
    (el) => typeof el.props?.className === 'string' && el.props.className.split(/\s+/).includes(cls),
  ).length > 0;
}

test('Real ConversationList.jsx renders awaiting-user priority, processes live SSE & incomplete snapshots, and opening does not clear', async () => {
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
    {
      id: 'c_wait_run',
      title: 'WaitingAndRunning',
      updated_at: '2026-12-16T00:00:00Z',
      chat_v2_awaiting_user: true,
      chat_v2_running: true,
      chat_v2_unread: true,
    },
    {
      id: 'c_run',
      title: 'RunningOnly',
      updated_at: '2026-12-15T00:00:00Z',
      chat_v2_awaiting_user: false,
      chat_v2_running: true,
      chat_v2_unread: true,
    },
    {
      id: 'c_unread',
      title: 'UnreadOnly',
      updated_at: '2026-12-14T00:00:00Z',
      chat_v2_awaiting_user: false,
      chat_v2_running: false,
      chat_v2_unread: true,
    },
  ];

  // Controlled SSE stream queue
  const encoder = new TextEncoder();
  const pendingChunks = [];
  let waitResolve = null;
  let streamClosed = false;
  const pushSse = (obj) => {
    const chunk = encoder.encode(`data: ${JSON.stringify(obj)}\n\n`);
    if (waitResolve) {
      const r = waitResolve;
      waitResolve = null;
      r({ done: false, value: chunk });
    } else {
      pendingChunks.push(chunk);
    }
  };
  const closeSse = () => {
    streamClosed = true;
    if (waitResolve) {
      const r = waitResolve;
      waitResolve = null;
      r({ done: true, value: undefined });
    }
  };

  const origFetch = globalThis.fetch;
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const navigated = [];

  globalThis.document = { body: {}, addEventListener() {}, removeEventListener() {} };
  globalThis.window = {
    innerWidth: 1280,
    innerHeight: 800,
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    open() {},
  };
  globalThis.fetch = async (url) => {
    if (String(url).includes('/conversations/inbox/stream')) {
      return {
        ok: true,
        status: 200,
        body: {
          getReader() {
            return {
              async read() {
                if (pendingChunks.length > 0) {
                  return { done: false, value: pendingChunks.shift() };
                }
                if (streamClosed) return { done: true, value: undefined };
                return new Promise((resolve) => {
                  waitResolve = resolve;
                });
              },
            };
          },
        },
      };
    }
    return { ok: true, status: 200, json: async () => seedConvs };
  };

  let sseStarted = false;
  const cleanups = [];
  harness.ReactMock.useEffect = (fn) => {
    const src = String(fn);
    if (!sseStarted && src.includes('/conversations/inbox/stream')) {
      sseStarted = true;
      const cleanup = fn();
      if (typeof cleanup === 'function') cleanups.push(cleanup);
    }
  };

  const DummyComp = () => null;
  const fakeRequire = (spec) => {
    if (spec === 'react') return { __esModule: true, default: harness.ReactMock, ...harness.ReactMock };
    if (spec === 'react-dom') return { createPortal: (node) => node };
    if (spec === 'react-router-dom') return { useNavigate: () => (to) => navigated.push(to) };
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
          user: { id: 'u_web_1' },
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

  const flush = () => new Promise((resolve) => setTimeout(resolve, 15));

  try {
    const mod = { exports: {} };
    const fn = new Function('require', 'module', 'exports', 'React', built.outputFiles[0].text);
    fn(fakeRequire, mod, mod.exports, harness.ReactMock);
    const ConversationList = mod.exports.default;

    const props = {
      activeConversationId: null,
      onNewChat: () => {},
    };

    // 1) Initial snapshot from sidebar cache + inbox_snapshot establishes single-slot priority
    let tree = harness.render(ConversationList, props);
    assert.equal(sseStarted, true, 'SSE effect must start');

    pushSse({
      type: 'inbox_snapshot',
      running: { c_wait_run: true, c_run: true },
      unread: { c_wait_run: true, c_run: true, c_unread: true },
      awaiting_user: { c_wait_run: true },
    });
    await flush();

    tree = harness.render(ConversationList, props);
    const rowWaitRun = findRowByTitle(tree, 'WaitingAndRunning');
    const rowRun = findRowByTitle(tree, 'RunningOnly');
    const rowUnread = findRowByTitle(tree, 'UnreadOnly');
    assert.ok(rowWaitRun && rowRun && rowUnread);

    assert.equal(hasClass(rowWaitRun, 'inbox-awaiting-user'), true, 'awaiting_user must win over running and unread');
    const awaitingEl = collectElements(rowWaitRun, (el) => el.props?.className === 'inbox-awaiting-user')[0];
    assert.ok(awaitingEl, 'awaiting-user indicator element must exist');
    assert.equal(awaitingEl.props['aria-label'], '等待你回应');
    assert.equal(
      collectElements(awaitingEl, (el) => el.type === 'path' && el.props?.d === 'M7.9 20A9 9 0 1 0 4 16.1L2 22Z').length,
      1,
      'awaiting-user icon must render speech bubble outline path',
    );
    assert.equal(
      collectElements(awaitingEl, (el) => el.type === 'circle' && el.props?.cy === '12').length,
      3,
      'awaiting-user icon must render 3 dots inside the speech bubble',
    );
    assert.equal(hasClass(rowWaitRun, 'inbox-run-spinner'), false, 'spinner must not show when awaiting_user is active');
    assert.equal(hasClass(rowWaitRun, 'inbox-unread-check'), false, 'unread check must not show when awaiting_user is active');
    assert.equal(hasClass(rowRun, 'inbox-run-spinner'), true);
    assert.equal(hasClass(rowUnread, 'inbox-unread-check'), true);

    // 2) Clicking a waiting conversation navigates to it but does NOT clear awaiting_user
    rowWaitRun.props.onClick({ metaKey: false, ctrlKey: false, shiftKey: false, altKey: false });
    assert.deepEqual(navigated, ['/c/c_wait_run']);
    tree = harness.render(ConversationList, { ...props, activeConversationId: 'c_wait_run' });
    assert.equal(
      hasClass(findRowByTitle(tree, 'WaitingAndRunning'), 'inbox-awaiting-user'),
      true,
      'opening a waiting conversation must NOT clear its awaiting-user icon',
    );

    // 3) Live SSE conversation_awaiting_user(true) upgrades c_run from spinner -> awaiting-user
    pushSse({
      type: 'conversation_awaiting_user',
      conversation_id: 'c_run',
      awaiting: true,
      kind: 'ask_user_question',
      reason: 'bridged',
    });
    await flush();
    tree = harness.render(ConversationList, props);
    assert.equal(hasClass(findRowByTitle(tree, 'RunningOnly'), 'inbox-awaiting-user'), true);
    assert.equal(hasClass(findRowByTitle(tree, 'RunningOnly'), 'inbox-run-spinner'), false);

    // 4) Incomplete inbox_snapshot (awaiting_user: null) and legacy snapshot (no key) MUST preserve state
    pushSse({ type: 'inbox_snapshot', running: { c_run: true }, awaiting_user: null });
    pushSse({ type: 'inbox_snapshot', running: { c_run: true } });
    await flush();
    tree = harness.render(ConversationList, props);
    assert.equal(hasClass(findRowByTitle(tree, 'WaitingAndRunning'), 'inbox-awaiting-user'), true);
    assert.equal(hasClass(findRowByTitle(tree, 'RunningOnly'), 'inbox-awaiting-user'), true);

    // 5) Live SSE conversation_awaiting_user(false) clears c_run back to running spinner
    pushSse({
      type: 'conversation_awaiting_user',
      conversation_id: 'c_run',
      awaiting: false,
      kind: 'ask_user_question',
      reason: 'resolved',
    });
    await flush();
    tree = harness.render(ConversationList, props);
    assert.equal(hasClass(findRowByTitle(tree, 'RunningOnly'), 'inbox-awaiting-user'), false);
    assert.equal(hasClass(findRowByTitle(tree, 'RunningOnly'), 'inbox-run-spinner'), true);

    // 6) Complete inbox_snapshot reconciles to empty map when no conversation awaits
    pushSse({ type: 'inbox_snapshot', running: {}, unread: { c_unread: true }, awaiting_user: {} });
    await flush();
    tree = harness.render(ConversationList, props);
    assert.equal(hasClass(findRowByTitle(tree, 'WaitingAndRunning'), 'inbox-awaiting-user'), false);
    assert.equal(hasClass(findRowByTitle(tree, 'UnreadOnly'), 'inbox-unread-check'), true);
  } finally {
    closeSse();
    for (const c of cleanups) c();
    globalThis.fetch = origFetch;
    globalThis.document = origDoc;
    globalThis.window = origWin;
  }
});

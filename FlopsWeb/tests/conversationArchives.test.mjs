import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const esbuild = require('esbuild');

function createHookHarness() {
  const states = [];
  const refs = [];
  const effects = [];
  let sIdx = 0;
  let rIdx = 0;
  let eIdx = 0;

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
    useEffect(fn, deps) {
      const i = eIdx++;
      const prev = effects[i];
      const changed = !prev || !deps || !prev.deps || deps.length !== prev.deps.length || deps.some((d, k) => !Object.is(d, prev.deps[k]));
      if (changed) {
        if (prev && typeof prev.cleanup === 'function') prev.cleanup();
        const cleanup = fn();
        effects[i] = { deps, cleanup };
      }
    },
    useLayoutEffect() {},
  };

  return {
    ReactMock,
    render(Component, props) {
      sIdx = 0;
      rIdx = 0;
      eIdx = 0;
      return Component(props);
    },
    unmount() {
      for (const eff of effects) {
        if (eff && typeof eff.cleanup === 'function') eff.cleanup();
      }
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

async function flushMicrotasks() {
  for (let i = 0; i < 20; i += 1) await Promise.resolve();
}

test('useConversationArchives syncs account state, handles account switch & 404, and never touches legacy localStorage', async () => {
  const hookPath = path.resolve(process.cwd(), 'src/hooks/useConversationArchives.js');
  const built = await esbuild.build({
    entryPoints: [hookPath],
    bundle: true,
    write: false,
    format: 'cjs',
    external: ['react'],
  });

  const harness = createHookHarness();
  const mod = { exports: {} };
  new Function('require', 'module', 'exports', built.outputFiles[0].text)(
    (spec) => {
      if (spec === 'react') return harness.ReactMock;
      throw new Error(`unexpected require ${spec}`);
    },
    mod,
    mod.exports,
  );
  const { useConversationArchives } = mod.exports;

  // Seed legacy localStorage with restored conversation IDs
  const LEGACY_KEY = 'flops_conversation_archived_ids';
  const legacyPayload = JSON.stringify(['restored-on-mobile', 'other-account-conv']);
  const lsStore = new Map([[LEGACY_KEY, legacyPayload]]);
  let lsWrites = 0;
  let lsDeletes = 0;
  const origWindow = globalThis.window;
  const origDoc = globalThis.document;
  const origFetch = globalThis.fetch;

  globalThis.window = {
    addEventListener() {},
    removeEventListener() {},
    localStorage: {
      getItem: (k) => lsStore.get(k) ?? null,
      setItem: (k, v) => { lsWrites += 1; lsStore.set(k, v); },
      removeItem: (k) => { lsDeletes += 1; lsStore.delete(k); },
    },
  };
  globalThis.document = {
    visibilityState: 'visible',
    addEventListener() {},
    removeEventListener() {},
  };

  const fetchCalls = [];
  let delayedU1Resolve;
  let mode = 'normal';

  globalThis.fetch = async (url, init = {}) => {
    const method = init.method || 'GET';
    fetchCalls.push({ url, method, body: init.body ? JSON.parse(init.body) : null });
    if (mode === 'old-server') {
      return { ok: false, status: 404, json: async () => ({ detail: 'Not Found' }) };
    }
    if (mode === 'delayed-u1') {
      return new Promise((resolve) => {
        delayedU1Resolve = () => resolve({
          ok: true,
          status: 200,
          json: async () => ({ conversation_ids: ['u1-private'], epoch: 'e1', seq: 5 }),
        });
      });
    }
    if (method === 'PUT') {
      const id = decodeURIComponent(url.split('/').pop());
      const body = JSON.parse(init.body);
      return {
        ok: true,
        status: 200,
        json: async () => ({
          conversation_ids: body.archived ? [id] : [],
          epoch: 'e1',
          seq: body.archived ? 3 : 4,
        }),
      };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({ conversation_ids: [], epoch: 'e1', seq: 2 }),
    };
  };

  try {
    let api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u1',
      getAuthHeaders: () => ({ Authorization: 'Bearer t1' }),
    });
    await flushMicrotasks();
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u1',
      getAuthHeaders: () => ({ Authorization: 'Bearer t1' }),
    });

    assert.equal(api.archiveSupported, true);
    assert.deepEqual(api.archiveIds, []);
    // Must NOT auto-upload legacy localStorage IDs and must NOT write or delete legacy key
    assert.equal(fetchCalls.filter((c) => c.method === 'PUT').length, 0);
    assert.equal(lsWrites, 0);
    assert.equal(lsDeletes, 0);
    assert.equal(lsStore.get(LEGACY_KEY), legacyPayload);

    // Archive and restore via account API
    await api.setConversationArchived('c1', true);
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u1',
      getAuthHeaders: () => ({ Authorization: 'Bearer t1' }),
    });
    assert.equal(api.archivedIds.has('c1'), true);
    assert.equal(lsWrites, 0);
    assert.equal(lsDeletes, 0);

    // Account switch while u1 refresh is in flight
    mode = 'delayed-u1';
    const pendingRefresh = api.refreshArchives();
    mode = 'normal';
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u2',
      getAuthHeaders: () => ({ Authorization: 'Bearer t2' }),
    });
    await flushMicrotasks();
    delayedU1Resolve?.();
    await pendingRefresh;
    await flushMicrotasks();
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u2',
      getAuthHeaders: () => ({ Authorization: 'Bearer t2' }),
    });
    assert.equal(api.archivedIds.has('u1-private'), false);
    assert.deepEqual(api.archiveIds, []);

    // Old server 404 degrades silently without surfacing error or reading legacy localStorage
    mode = 'old-server';
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u3',
      getAuthHeaders: () => ({ Authorization: 'Bearer t3' }),
    });
    await flushMicrotasks();
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u3',
      getAuthHeaders: () => ({ Authorization: 'Bearer t3' }),
    });
    assert.equal(api.archiveSupported, false);
    assert.equal(api.archiveUnsupported, true);
    assert.equal(api.archiveError, '');
    assert.deepEqual(api.archiveIds, []);
    assert.equal(lsStore.get(LEGACY_KEY), legacyPayload);

    harness.unmount();
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
  }
});

test('Real Web ConversationHeaderMenu renders Archive / Unarchive toggle and hides on old server', async () => {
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
    plugins: [{
      name: 'ignore-css',
      setup(build) {
        build.onLoad({ filter: /\.css$/ }, () => ({ contents: '', loader: 'js' }));
      },
    }],
  });

  const harness = createHookHarness();
  const Icon = () => null;
  const mod = { exports: {} };
  new Function('require', 'module', 'exports', 'React', built.outputFiles[0].text)(
    (spec) => {
      if (spec === 'react') return harness.ReactMock;
      if (spec === 'lucide-react') {
        return { Archive: Icon, ArchiveRestore: Icon, Bug: Icon, GitBranch: Icon, Info: Icon, Lock: Icon, Mail: Icon };
      }
      throw new Error(`unexpected require ${spec}`);
    },
    mod,
    mod.exports,
    harness.ReactMock,
  );
  const ConversationHeaderMenu = mod.exports.default;
  const origDoc = globalThis.document;
  globalThis.document = { addEventListener() {}, removeEventListener() {} };

  try {
  let toggled = 0;
  let tree = harness.render(ConversationHeaderMenu, {
    conversation: { id: 'c1', encrypted: true },
    hasKUser: true,
    isArchived: false,
    onToggleArchive: () => { toggled += 1; },
    onOpenInfo: () => {},
    onOpenDiag: () => {},
  });
  const trigger = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '当前对话选项')[0];
  trigger.props.onClick();

  tree = harness.render(ConversationHeaderMenu, {
    conversation: { id: 'c1', encrypted: true },
    hasKUser: true,
    isArchived: false,
    onToggleArchive: () => { toggled += 1; },
    onOpenInfo: () => {},
    onOpenDiag: () => {},
  });
  const archiveBtn = collectElements(tree, (el) => el.type === 'button' && textOf(el).includes('归档对话'))[0];
  assert.ok(archiveBtn, 'should render 归档对话 when active');
  archiveBtn.props.onClick();
  assert.equal(toggled, 1);

  // Reopen as archived -> should show 取消归档
  trigger.props.onClick();
  tree = harness.render(ConversationHeaderMenu, {
    conversation: { id: 'c1', encrypted: true },
    hasKUser: true,
    isArchived: true,
    onToggleArchive: () => { toggled += 1; },
    onOpenInfo: () => {},
    onOpenDiag: () => {},
  });
  assert.ok(collectElements(tree, (el) => el.type === 'button' && textOf(el).includes('取消归档')).length === 1);

  // Old server (onToggleArchive undefined) -> hidden
  tree = harness.render(ConversationHeaderMenu, {
    conversation: { id: 'c1', encrypted: true },
    hasKUser: true,
    isArchived: false,
    onOpenInfo: () => {},
    onOpenDiag: () => {},
  });
  assert.equal(collectElements(tree, (el) => el.type === 'button' && textOf(el).includes('归档')).length, 0);
  harness.unmount();
  } finally {
    globalThis.document = origDoc;
  }
});

test('Real Web ConversationList respects archiveSupported, dispatches server archive/unarchive, and forwards SSE frames', async () => {
  const listPath = path.resolve(process.cwd(), 'src/components/ConversationList.jsx');
  const built = await esbuild.build({
    entryPoints: [listPath],
    bundle: true,
    write: false,
    format: 'cjs',
    jsx: 'transform',
    jsxFactory: 'React.createElement',
    jsxFragment: 'React.Fragment',
    external: [
      'react', 'react-dom', 'react-router-dom', '@tanstack/react-virtual', 'lucide-react',
      '../userSystem/app/index.js', '../context/DisplaySettingsContext.jsx',
      '../utils/sidebarSnapshotCache.js', '../utils/flowtaskSidebarStorage.js',
      '../utils/convTitleDecrypt.js', '../utils/subagentAccessEvents.js',
      '../flops-chat-ui', '../flops-chat-ui/backgroundTasks.js',
      '../flops-chat-ui/UsageHoverTooltip.jsx', '../utils/clientInstance.js',
      '../utils/userTime.js', '../utils/conversationTimeSort.js',
      './FlowtaskCreateProjectModal.jsx', './FlowtaskCreateFolderModal.jsx',
      './sidebarRowsModel.js',
    ],
    plugins: [{
      name: 'ignore-css',
      setup(build) {
        build.onLoad({ filter: /\.css$/ }, () => ({ contents: '', loader: 'js' }));
      },
    }],
  });

  const harness = createHookHarness();
  const Icon = () => null;
  const seedConvs = [
    { id: 'c1', title: 'Active Conv', updated_at: '2026-12-15T10:00:00Z' },
    { id: 'c2', title: 'Archived Conv', updated_at: '2026-12-15T09:00:00Z' },
  ];
  const mod = { exports: {} };
  const origWindow = globalThis.window;
  const origDoc = globalThis.document;
  globalThis.window = {
    addEventListener() {},
    removeEventListener() {},
    matchMedia: () => ({ matches: true }),
    setTimeout,
    clearTimeout,
  };
  globalThis.document = { body: {} };

  try {
    new Function('require', 'module', 'exports', 'React', built.outputFiles[0].text)(
      (spec) => {
        if (spec === 'react') return harness.ReactMock;
        if (spec === 'react-dom') return { createPortal: (node) => node };
        if (spec === 'react-router-dom') return { useNavigate: () => () => {} };
        if (spec === '@tanstack/react-virtual') {
          return {
            useVirtualizer: ({ count }) => ({
              getTotalSize: () => count * 48,
              getVirtualItems: () => Array.from({ length: count }, (_, index) => ({ index, key: `k${index}`, start: index * 48 })),
              measureElement: () => {},
            }),
          };
        }
        if (spec === 'lucide-react') {
          return new Proxy({}, { get: () => Icon });
        }
        if (spec === '../userSystem/app/index.js') {
          return {
            useAuthContext: () => ({
              authenticated: false,
              getAuthHeaders: () => ({ Authorization: 'Bearer tok' }),
              user: { id: 'u1' },
            }),
          };
        }
        if (spec === '../context/DisplaySettingsContext.jsx') return { useDisplaySettings: () => ({ timeZone: 'UTC' }) };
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
        if (spec === '../utils/flowtaskSidebarStorage.js') {
          return {
            getExpandedFlowtaskProjectIds: () => new Set(),
            setExpandedFlowtaskProjectIds: () => {},
            getProjectArchivedExpandedIds: () => new Set(),
            setProjectArchivedExpandedIds: () => {},
            getGlobalArchivedSectionExpanded: () => true,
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
        if (spec === '../flops-chat-ui/UsageHoverTooltip.jsx') return { default: ({ children }) => children };
        if (spec === '../utils/clientInstance.js') return { getFlopsClientInstanceId: () => 'inst', withClientInstanceHeader: (h) => h };
        if (spec === '../utils/userTime.js') return { formatUserDateTime: () => 'now', userInstantEpoch: () => 0 };
        if (spec === '../utils/conversationTimeSort.js') {
          return { filterAndSortArchivedByUpdatedAtDesc: (convs, ids) => convs.filter((c) => ids.has(String(c.id))) };
        }
        if (spec === './FlowtaskCreateProjectModal.jsx' || spec === './FlowtaskCreateFolderModal.jsx') {
          return { default: () => null };
        }
        if (spec === './sidebarRowsModel.js') {
          return {
            buildSidebarRows: ({ conversations, archivedIds }) =>
              conversations.map((conv) => ({
                type: 'conversation',
                key: `conv:${conv.id}`,
                conv,
                archived: archivedIds.has(String(conv.id)),
              })),
          };
        }
        throw new Error(`unexpected require ${spec}`);
      },
      mod,
      mod.exports,
      harness.ReactMock,
    );

    const ConversationList = mod.exports.default;
    const calls = [];
    const onSetConversationArchived = async (id, archived) => { calls.push({ id, archived }); };

    // Supported server: archive & unarchive buttons rendered and invoke server callback
    let tree = harness.render(ConversationList, {
      activeConversationId: 'c1',
      archivedIds: new Set(['c2']),
      archiveSupported: true,
      onSetConversationArchived,
    });
    const archiveBtns = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '归档');
    const unarchiveBtns = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '取消归档');
    assert.equal(archiveBtns.length, 1);
    assert.equal(unarchiveBtns.length, 1);
    archiveBtns[0].props.onClick({ stopPropagation() {} });
    unarchiveBtns[0].props.onClick({ stopPropagation() {} });
    assert.deepEqual(calls, [
      { id: 'c1', archived: true },
      { id: 'c2', archived: false },
    ]);

    // Old server: archiveSupported=false hides archive & unarchive buttons
    tree = harness.render(ConversationList, {
      activeConversationId: 'c1',
      archivedIds: new Set(),
      archiveSupported: false,
      onSetConversationArchived,
    });
    assert.equal(collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '归档').length, 0);
    assert.equal(collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '取消归档').length, 0);

    // Verify source does not import legacy localStorage archive storage in ConversationList or FlowtaskProjectDetailPage
    const listSrc = fs.readFileSync(listPath, 'utf8');
    const projSrc = fs.readFileSync(path.resolve(process.cwd(), 'src/components/FlowtaskProjectDetailPage.jsx'), 'utf8');
    assert.equal(listSrc.includes('conversationArchiveStorage'), false);
    assert.equal(projSrc.includes('conversationArchiveStorage'), false);
    assert.ok(listSrc.includes("msg.type === 'conversation_archives'"));
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
  }
});

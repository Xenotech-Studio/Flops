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
  let pendingEffects = [];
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
        pendingEffects.push({ i, prev, fn, deps });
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
      pendingEffects = [];
      const result = Component(props);
      const toRun = pendingEffects;
      pendingEffects = [];
      for (const eff of toRun) {
        if (eff.prev && typeof eff.prev.cleanup === 'function') eff.prev.cleanup();
        const cleanup = eff.fn();
        effects[eff.i] = { deps: eff.deps, cleanup };
      }
      return result;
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
  for (let i = 0; i < 24; i += 1) await Promise.resolve();
}

test('Finding 1 & 3: useConversationArchives preserves verified legacy archives on first paint/slow GET/404, isolates accounts, persists restore per-account, and never auto-PUTs or deletes legacy key', async () => {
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

  const LEGACY_KEY = 'flops_conversation_archived_ids';
  const legacyPayload = JSON.stringify(['u1-legacy-arch', 'u2-private-arch', 'unowned-id']);
  const lsStore = new Map([[LEGACY_KEY, legacyPayload]]);
  let legacyKeyWrites = 0;
  let legacyKeyDeletes = 0;
  const origWindow = globalThis.window;
  const origDoc = globalThis.document;
  const origFetch = globalThis.fetch;

  globalThis.window = {
    location: { origin: 'https://flops.example.test' },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    setTimeout: () => 1,
    clearTimeout: () => {},
    matchMedia: () => ({ matches: true }),
    localStorage: {
      getItem: (k) => lsStore.get(k) ?? null,
      setItem: (k, v) => {
        if (k === LEGACY_KEY) legacyKeyWrites += 1;
        lsStore.set(k, String(v));
      },
      removeItem: (k) => {
        if (k === LEGACY_KEY) legacyKeyDeletes += 1;
        lsStore.delete(k);
      },
    },
  };
  globalThis.document = {
    visibilityState: 'visible',
    addEventListener() {},
    removeEventListener() {},
  };

  const fetchCalls = [];
  let slowGetResolve = null;
  let mode = 'slow-get';

  globalThis.fetch = async (url, init = {}) => {
    const method = init.method || 'GET';
    fetchCalls.push({ url, method, signal: init.signal, body: init.body ? JSON.parse(init.body) : null });
    if (mode === 'slow-get') {
      return new Promise((resolve) => {
        slowGetResolve = () => resolve({
          ok: true,
          status: 200,
          json: async () => ({ conversation_ids: [], epoch: 'e1', seq: 2 }),
        });
      });
    }
    if (mode === 'old-server') {
      return { ok: false, status: 404, json: async () => ({ detail: 'Not Found' }) };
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
    return { ok: true, status: 200, json: async () => ({ conversation_ids: [], epoch: 'e1', seq: 2 }) };
  };

  try {
    // Unknown account (logged out): ZERO legacy IDs exposed
    let api = harness.render(useConversationArchives, {
      authenticated: false,
      userId: null,
      getAuthHeaders: () => ({}),
      ownedConversationIds: new Set(['u1-legacy-arch']),
    });
    assert.equal(api.archivedIds.size, 0);
    assert.equal(api.canOpenArchivedView, false);

    // First paint + slow GET for u1: ONLY verified-owned u1-legacy-arch stays archived (NEVER dumped to active!)
    // u2-private-arch and unowned-id do NOT leak into u1!
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u1',
      getAuthHeaders: () => ({ Authorization: 'Bearer t1' }),
      ownedConversationIds: new Set(['u1-legacy-arch', 'u1-active']),
    });
    assert.deepEqual([...api.archivedIds], ['u1-legacy-arch']);
    assert.equal(api.canOpenArchivedView, true);
    assert.equal(fetchCalls.filter((c) => c.method === 'PUT').length, 0);

    // Resolve slow GET (server empty) -> u1-legacy-arch STILL stays archived, ZERO auto-PUT!
    slowGetResolve();
    await flushMicrotasks();
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u1',
      getAuthHeaders: () => ({ Authorization: 'Bearer t1' }),
      ownedConversationIds: new Set(['u1-legacy-arch', 'u1-active']),
    });
    assert.equal(api.archiveSupported, true);
    assert.deepEqual([...api.archivedIds], ['u1-legacy-arch']);
    assert.equal(fetchCalls.filter((c) => c.method === 'PUT').length, 0);

    // Restore u1-legacy-arch -> persists per-account dismissal, original legacy key NEVER modified/deleted
    await api.setConversationArchived('u1-legacy-arch', false);
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u1',
      getAuthHeaders: () => ({ Authorization: 'Bearer t1' }),
      ownedConversationIds: new Set(['u1-legacy-arch', 'u1-active']),
    });
    assert.equal(api.archivedIds.has('u1-legacy-arch'), false);
    assert.equal(legacyKeyWrites, 0);
    assert.equal(legacyKeyDeletes, 0);
    assert.equal(lsStore.get(LEGACY_KEY), legacyPayload);

    // Switch to u2 on old server (404): u1's restore does NOT affect u2, u2 keeps its verified legacy archive AND can locally archive/restore
    mode = 'old-server';
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u2',
      getAuthHeaders: () => ({ Authorization: 'Bearer t2' }),
      ownedConversationIds: new Set(['u2-private-arch', 'u2-new']),
    });
    await flushMicrotasks();
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u2',
      getAuthHeaders: () => ({ Authorization: 'Bearer t2' }),
      ownedConversationIds: new Set(['u2-private-arch', 'u2-new']),
    });
    assert.equal(api.archiveSupported, false);
    assert.equal(api.archiveUnsupported, true);
    assert.equal(api.canArchive, true);
    assert.deepEqual([...api.archivedIds], ['u2-private-arch']);

    await api.setConversationArchived('u2-new', true);
    api = harness.render(useConversationArchives, {
      authenticated: true,
      userId: 'u2',
      getAuthHeaders: () => ({ Authorization: 'Bearer t2' }),
      ownedConversationIds: new Set(['u2-private-arch', 'u2-new']),
    });
    assert.equal(api.archivedIds.has('u2-new'), true);
    assert.equal(legacyKeyWrites, 0);
    assert.equal(legacyKeyDeletes, 0);
    assert.equal(lsStore.get(LEGACY_KEY), legacyPayload);

    harness.unmount();
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
  }
});

test('Findings 2, 3, 4: Real Web ConversationList binds SSE connectionId (no inbox_snapshot reset), aborts & drops stale account responses with zero frame-0 leak, and blocks navigation on archive failure', async () => {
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
  let currentUser = { id: 'u1' };
  let navigatedTo = [];
  const cachedWrites = [];
  const archiveFrameMetas = [];
  let slowU1ConvResolve = null;
  let u1ConvSignal = null;
  let sseReadCount = 0;

  const origWindow = globalThis.window;
  const origDoc = globalThis.document;
  const origFetch = globalThis.fetch;

  globalThis.window = {
    location: { origin: 'https://flops.example.test' },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    matchMedia: () => ({ matches: true }),
    setTimeout,
    clearTimeout,
  };
  globalThis.document = { body: {} };

  const encoder = new TextEncoder();
  const sseChunks = [
    encoder.encode(`data: ${JSON.stringify({ type: 'inbox_snapshot', running: {}, unread: {} })}\n\n`),
    encoder.encode(`data: ${JSON.stringify({ type: 'conversation_archives', conversation_ids: ['a1'], epoch: 'e1', seq: 1 })}\n\n`),
    encoder.encode(`data: ${JSON.stringify({ type: 'inbox_snapshot', running: {}, unread: {} })}\n\n`),
    encoder.encode(`data: ${JSON.stringify({ type: 'conversation_archives', conversation_ids: ['a1', 'a2'], epoch: 'e1', seq: 2 })}\n\n`),
  ];

  globalThis.fetch = async (url, init = {}) => {
    const u = String(url);
    if (u.endsWith('/conversations')) {
      if (currentUser.id === 'u1') {
        u1ConvSignal = init.signal;
        return new Promise((resolve) => {
          slowU1ConvResolve = () => resolve({
            ok: true,
            status: 200,
            json: async () => [{ id: 'u1-delayed-secret', title: 'U1 Secret', updated_at: '2026-12-15T10:00:00Z' }],
          });
        });
      }
      return {
        ok: true,
        status: 200,
        json: async () => [{ id: 'u2-own', title: 'U2 Own', updated_at: '2026-12-15T10:00:00Z' }],
      };
    }
    if (u.includes('/inbox/stream')) {
      let idx = 0;
      return {
        ok: true,
        status: 200,
        body: {
          getReader() {
            return {
              async read() {
                if (init.signal?.aborted) return { done: true, value: undefined };
                if (idx < sseChunks.length) {
                  sseReadCount += 1;
                  return { done: false, value: sseChunks[idx++] };
                }
                return new Promise((resolve) => {
                  init.signal?.addEventListener('abort', () => resolve({ done: true, value: undefined }), { once: true });
                });
              },
            };
          },
        },
      };
    }
    return { ok: true, status: 200, json: async () => ({ projects: [], folders: [] }) };
  };

  try {
    const mod = { exports: {} };
    new Function('require', 'module', 'exports', 'React', built.outputFiles[0].text)(
      (spec) => {
        if (spec === 'react') return harness.ReactMock;
        if (spec === 'react-dom') return { createPortal: (node) => node };
        if (spec === 'react-router-dom') return { useNavigate: () => (to) => navigatedTo.push(to) };
        if (spec === '@tanstack/react-virtual') {
          return {
            useVirtualizer: ({ count }) => ({
              getTotalSize: () => count * 48,
              getVirtualItems: () => Array.from({ length: count }, (_, index) => ({ index, key: `k${index}`, start: index * 48 })),
              measureElement: () => {},
            }),
          };
        }
        if (spec === 'lucide-react') return new Proxy({}, { get: () => Icon });
        if (spec === '../userSystem/app/index.js') {
          return {
            useAuthContext: () => ({
              authenticated: true,
              getAuthHeaders: () => ({ Authorization: `Bearer tok-${currentUser.id}` }),
              user: currentUser,
            }),
          };
        }
        if (spec === '../context/DisplaySettingsContext.jsx') return { useDisplaySettings: () => ({ timeZone: 'UTC' }) };
        if (spec === '../utils/sidebarSnapshotCache.js') {
          return {
            readSidebarSnapshot: (uid) => (
              uid === 'u1'
                ? {
                    conversations: [
                      { id: 'c1', title: 'U1 Active', updated_at: '2026-12-15T10:00:00Z' },
                      { id: 'c2', title: 'U1 Neighbor', updated_at: '2026-12-15T09:00:00Z' },
                    ],
                    projects: [],
                    foldersByProject: {},
                  }
                : null
            ),
            writeSidebarConversations: (uid, rows) => cachedWrites.push({ uid, ids: rows.map((r) => r.id) }),
            writeSidebarProjects: () => {},
            writeSidebarFoldersByProject: () => {},
            conversationListFingerprint: (rows) => JSON.stringify((rows || []).map((r) => r.id)),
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

    // 1. Mount as u1: real inbox SSE delivers 2 conversation_archives across duplicate inbox_snapshot
    let shouldFailArchive = true;
    let tree = harness.render(ConversationList, {
      activeConversationId: 'c1',
      archivedIds: new Set(),
      archiveSupported: true,
      canArchive: true,
      onArchiveFrame: (msg, meta) => archiveFrameMetas.push({ seq: msg.seq, meta }),
      onSetConversationArchived: async () => {
        if (shouldFailArchive) throw new Error('HTTP 500');
      },
    });
    await flushMicrotasks();

    // Finding 2C: Both SSE archive frames on same stream carry IDENTICAL connectionId (duplicate inbox_snapshot did NOT reset it!)
    assert.equal(sseReadCount, 4);
    assert.equal(archiveFrameMetas.length, 2);
    assert.equal(archiveFrameMetas[0].meta.connectionId, archiveFrameMetas[1].meta.connectionId);
    assert.ok(archiveFrameMetas[0].meta.accountKey.endsWith('|u1'));

    // Finding 4: Archiving currently active conversation c1 when PUT FAILS must NOT navigate!
    const archiveBtns = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '归档');
    archiveBtns[0].props.onClick({ stopPropagation() {} });
    await flushMicrotasks();
    assert.deepEqual(navigatedTo, [], 'must NOT navigate away when archive PUT fails');

    // When PUT succeeds -> navigates to neighbor c2!
    shouldFailArchive = false;
    tree = harness.render(ConversationList, {
      activeConversationId: 'c1',
      archivedIds: new Set(),
      archiveSupported: true,
      canArchive: true,
      onArchiveFrame: (msg, meta) => archiveFrameMetas.push({ seq: msg.seq, meta }),
      onSetConversationArchived: async () => {},
    });
    const archiveBtns2 = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '归档');
    archiveBtns2[0].props.onClick({ stopPropagation() {} });
    await flushMicrotasks();
    assert.deepEqual(navigatedTo, ['/c/c2']);

    // Finding 3: Switch to u2 while u1's GET /conversations is still in flight
    currentUser = { id: 'u2' };
    // First render frame of u2 MUST NOT display u1's conversations (zero-window isolation!)
    const u2FirstFrame = harness.render(ConversationList, {
      activeConversationId: '',
      archivedIds: new Set(),
      archiveSupported: true,
      canArchive: true,
      onArchiveFrame: () => {},
      onSetConversationArchived: async () => {},
    });
    const firstFrameText = textOf(u2FirstFrame);
    assert.equal(firstFrameText.includes('U1 Active'), false, 'frame 0 of u2 must NOT render u1 rows');
    assert.equal(u1ConvSignal?.aborted, true, 'switching account must abort u1 in-flight fetch');

    // Delayed u1 response finishes -> MUST be discarded (not written to u2 state or cache!)
    slowU1ConvResolve?.();
    await flushMicrotasks();
    assert.equal(
      cachedWrites.some((w) => w.ids.includes('u1-delayed-secret')),
      false,
      'delayed u1 conversation response must not pollute u2 cache',
    );
    const u2After = harness.render(ConversationList, {
      activeConversationId: '',
      archivedIds: new Set(),
      archiveSupported: true,
      canArchive: true,
      onArchiveFrame: () => {},
      onSetConversationArchived: async () => {},
    });
    assert.equal(textOf(u2After).includes('U1 Secret'), false);
    assert.equal(textOf(u2After).includes('U2 Own'), true);

    harness.unmount();
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
  }
});

test('Real Web ConversationHeaderMenu renders Archive / Unarchive toggle and hides when unavailable', async () => {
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
    assert.ok(archiveBtn);
    archiveBtn.props.onClick();
    assert.equal(toggled, 1);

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

    tree = harness.render(ConversationHeaderMenu, {
      conversation: { id: 'c1', encrypted: true },
      hasKUser: true,
      isArchived: false,
      onOpenInfo: () => {},
      onOpenDiag: () => {},
    });
    assert.equal(collectElements(tree, (el) => el.type === 'button' && textOf(el).includes('归档')).length, 0);
    harness.unmount();

    const listSrc = fs.readFileSync(path.resolve(process.cwd(), 'src/components/ConversationList.jsx'), 'utf8');
    const projSrc = fs.readFileSync(path.resolve(process.cwd(), 'src/components/FlowtaskProjectDetailPage.jsx'), 'utf8');
    assert.equal(listSrc.includes('conversationArchiveStorage'), false);
    assert.equal(projSrc.includes('conversationArchiveStorage'), false);
  } finally {
    globalThis.document = origDoc;
  }
});

test('R2 Finding 3: cold start reconciles persisted observedServerIds without resurrecting restored items, and isolates unobserved legacy IDs into explicit conflict panel', async () => {
  const hookPath = path.resolve(process.cwd(), 'src/hooks/useConversationArchives.js');
  const listPath = path.resolve(process.cwd(), 'src/components/ConversationList.jsx');
  const [hookBuilt, listBuilt] = await Promise.all([
    esbuild.build({
      entryPoints: [hookPath],
      bundle: true,
      write: false,
      format: 'cjs',
      external: ['react'],
    }),
    esbuild.build({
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
    }),
  ]);

  const LEGACY_KEY = 'flops_conversation_archived_ids';
  const legacyPayload = JSON.stringify(['c-observed-restored', 'c-unobserved-local', 'u2-other']);
  const lsStore = new Map([[LEGACY_KEY, legacyPayload]]);
  let legacyKeyMutations = 0;

  const origWindow = globalThis.window;
  const origDoc = globalThis.document;
  const origFetch = globalThis.fetch;

  globalThis.window = {
    location: { origin: 'https://flops.example.test' },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    setTimeout: () => 1,
    clearTimeout: () => {},
    matchMedia: () => ({ matches: true }),
    localStorage: {
      getItem: (k) => lsStore.get(k) ?? null,
      setItem: (k, v) => {
        if (k === LEGACY_KEY) legacyKeyMutations += 1;
        lsStore.set(k, String(v));
      },
      removeItem: (k) => {
        if (k === LEGACY_KEY) legacyKeyMutations += 1;
        lsStore.delete(k);
      },
    },
  };
  globalThis.document = {
    visibilityState: 'visible',
    addEventListener() {},
    removeEventListener() {},
  };

  let serverIds = ['c-observed-restored'];
  let serverSeq = 1;
  const putCalls = [];

  globalThis.fetch = async (url, init = {}) => {
    const method = (init.method || 'GET').toUpperCase();
    if (String(url).includes('/api/user/conversation-archives')) {
      if (method === 'PUT') {
        const id = decodeURIComponent(String(url).split('/').pop());
        const body = JSON.parse(init.body || '{}');
        putCalls.push({ id, archived: body.archived });
        if (body.archived && !serverIds.includes(id)) {
          serverIds = [id, ...serverIds];
          serverSeq += 1;
        } else if (!body.archived && serverIds.includes(id)) {
          serverIds = serverIds.filter((x) => x !== id);
          serverSeq += 1;
        }
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ conversation_ids: [...serverIds], epoch: 'e1', seq: serverSeq }),
      };
    }
    return { ok: true, status: 200, json: async () => [] };
  };

  try {
    // Session 1: observe c-observed-restored in server archives -> persisted per-account
    const h1 = createHookHarness();
    const m1 = { exports: {} };
    new Function('require', 'module', 'exports', hookBuilt.outputFiles[0].text)(
      (spec) => { if (spec === 'react') return h1.ReactMock; throw new Error(spec); },
      m1,
      m1.exports,
    );
    const props1 = {
      authenticated: true,
      userId: 'u1',
      getAuthHeaders: () => ({ Authorization: 'Bearer t1' }),
      ownedConversationIds: new Set(['c-observed-restored', 'c-unobserved-local', 'c-active']),
    };
    h1.render(m1.exports.useConversationArchives, props1);
    await flushMicrotasks();
    const s1Api = h1.render(m1.exports.useConversationArchives, props1);
    assert.ok(s1Api.syncedArchivedIds.has('c-observed-restored'));
    assert.deepEqual([...s1Api.legacyPendingIds], ['c-unobserved-local']);
    h1.unmount();

    // Another device restores c-observed-restored while Web is closed -> server first frame is []!
    serverIds = [];
    serverSeq = 2;

    // Session 2 (cold start: brand-new hook harness, zero in-memory state!)
    const h2 = createHookHarness();
    const m2 = { exports: {} };
    new Function('require', 'module', 'exports', hookBuilt.outputFiles[0].text)(
      (spec) => { if (spec === 'react') return h2.ReactMock; throw new Error(spec); },
      m2,
      m2.exports,
    );
    h2.render(m2.exports.useConversationArchives, props1);
    await flushMicrotasks();
    let s2Api = h2.render(m2.exports.useConversationArchives, props1);

    // c-observed-restored MUST NOT resurrect on cold start!
    assert.equal(s2Api.archivedIds.has('c-observed-restored'), false);
    assert.equal(s2Api.legacyPendingIds.has('c-observed-restored'), false);
    // c-unobserved-local stays out of active AND surfaces explicitly in legacyPendingIds (ZERO auto-PUT!)
    assert.equal(s2Api.archivedIds.has('c-unobserved-local'), true);
    assert.equal(s2Api.syncedArchivedIds.has('c-unobserved-local'), false);
    assert.deepEqual([...s2Api.legacyPendingIds], ['c-unobserved-local']);
    assert.equal(putCalls.length, 0);

    // Render real ConversationList.jsx with s2Api -> verifies explicit legacy conflict panel!
    const listHarness = createHookHarness();
    const listMod = { exports: {} };
    const convs = [
      { id: 'c-active', title: 'Active Chat', updated_at: '2026-12-15T10:00:00Z' },
      { id: 'c-observed-restored', title: 'Restored On Mobile', updated_at: '2026-12-15T09:00:00Z' },
      { id: 'c-unobserved-local', title: 'Old Browser Only', updated_at: '2026-12-15T08:00:00Z' },
    ];
    const Dummy = () => null;
    new Function('require', 'module', 'exports', 'React', listBuilt.outputFiles[0].text)(
      (spec) => {
        if (spec === 'react') return { __esModule: true, default: listHarness.ReactMock, ...listHarness.ReactMock };
        if (spec === 'react-dom') return { createPortal: (n) => n };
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
          return { useAuthContext: () => ({ authenticated: true, getAuthHeaders: () => ({ Authorization: 'Bearer t1' }), user: { id: 'u1' } }) };
        }
        if (spec === '../context/DisplaySettingsContext.jsx') return { useDisplaySettings: () => ({ timeZone: 'UTC' }) };
        if (spec === '../utils/sidebarSnapshotCache.js') {
          return {
            readSidebarSnapshot: () => ({ conversations: convs, projects: [], foldersByProject: {} }),
            writeSidebarConversations: () => {},
            writeSidebarProjects: () => {},
            writeSidebarFoldersByProject: () => {},
            conversationListFingerprint: (l) => JSON.stringify((l || []).map((c) => c.id)),
            projectListFingerprint: () => 'p',
            foldersByProjectFingerprint: () => 'f',
          };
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
          return { decryptConvListTitles: (x) => x, notifyKConvCacheUpdated: () => {}, KCONV_CACHE_UPDATED_EVENT: 'k' };
        }
        if (spec === '../utils/subagentAccessEvents.js') {
          return { CONVERSATION_ACCESS_REQUEST_EVENT: 'a', CONVERSATION_TITLES_REQUEST_EVENT: 'b', SUBAGENT_CHILD_SPAWNED_EVENT: 'c' };
        }
        if (spec === '../flops-chat-ui') return { autoMintPreMintChildren: async () => 0, base64ToBytes: () => new Uint8Array() };
        if (spec === '../flops-chat-ui/backgroundTasks.js') return { reduceBackgroundTasks: (p) => p };
        if (spec === '../flops-chat-ui/UsageHoverTooltip.jsx') return { __esModule: true, default: ({ children }) => children };
        if (spec === '../utils/clientInstance.js') return { getFlopsClientInstanceId: () => 'i', withClientInstanceHeader: (h) => h };
        if (spec === '../utils/userTime.js') return { formatUserDateTime: () => 'now', userInstantEpoch: () => 0 };
        if (spec === '../utils/conversationTimeSort.js') {
          return { filterAndSortArchivedByUpdatedAtDesc: (list, ids) => (list || []).filter((c) => ids.has(String(c.id))) };
        }
        if (spec === './sidebarRowsModel.js') {
          return {
            buildSidebarRows: ({ conversations: list, archivedIds: aIds }) =>
              (list || []).filter((c) => !aIds.has(String(c.id))).map((c) => ({ type: 'conversation', key: `conv:${c.id}`, conv: c, archived: false })),
          };
        }
        return { __esModule: true, default: Dummy };
      },
      listMod,
      listMod.exports,
      listHarness.ReactMock,
    );
    const ConversationList = listMod.exports.default;

    // Render real ConversationList.jsx in NORMAL view -> privacy check:
    // ONLY compact count + entry rendered; ZERO legacy conversation titles or actions!
    const listProps = {
      activeConversationId: 'c-active',
      archivedIds: s2Api.archivedIds,
      syncedArchivedIds: s2Api.syncedArchivedIds,
      legacyPendingIds: s2Api.legacyPendingIds,
      archiveSupported: s2Api.archiveSupported,
      canArchive: s2Api.canArchive,
      canOpenArchivedView: s2Api.canOpenArchivedView,
      onSetConversationArchived: s2Api.setConversationArchived,
      onSyncLegacyArchive: s2Api.syncLegacyArchiveToServer,
      onDismissLegacyArchive: s2Api.dismissLegacyArchive,
      onSyncAllLegacyArchives: s2Api.syncAllLegacyArchivesToServer,
      onDismissAllLegacyArchives: s2Api.dismissAllLegacyArchives,
    };
    let tree = listHarness.render(ConversationList, listProps);

    // Restored-on-Mobile item is back in active list!
    assert.ok(textOf(tree).includes('Restored On Mobile'));
    // R3 Finding 2: Normal view MUST NOT expose legacy archived titles or action buttons!
    assert.equal(textOf(tree).includes('Old Browser Only'), false, 'normal sidebar MUST NOT leak legacy archived title');
    assert.equal(collectElements(tree, (el) => el.props?.['data-legacy-archive-panel'] === 'true').length, 0);
    const entryBtn = collectElements(tree, (el) => el.props?.['data-legacy-archive-entry'] === 'true')[0];
    assert.ok(entryBtn, 'normal sidebar renders privacy-safe pending count entry');
    assert.ok(textOf(entryBtn).includes('1'));

    // User actively clicks entry -> switches into archived view -> NOW shows full conflict panel!
    entryBtn.props.onClick();
    tree = listHarness.render(ConversationList, listProps);

    let panel = collectElements(tree, (el) => el.props?.['data-legacy-archive-panel'] === 'true')[0];
    assert.ok(panel, 'explicit legacy local archive conflict panel renders inside archived view');
    assert.ok(textOf(panel).includes('本机旧归档（未同步'));
    assert.ok(textOf(panel).includes('Old Browser Only'));
    assert.equal(textOf(panel).includes('Restored On Mobile'), false);
    // Restore copy explicitly states browser-only scope!
    assert.ok(textOf(panel).includes('仅在此浏览器恢复到列表'));
    assert.ok(textOf(panel).includes('全部仅在此浏览器恢复到列表'));

    // Clicking "全部同步到账号" MUST NOT immediately fire PUT; requires explicit confirmation!
    const syncAllBtn = collectElements(panel, (el) => el.type === 'button' && textOf(el).trim() === '全部同步到账号')[0];
    assert.ok(syncAllBtn);
    syncAllBtn.props.onClick();
    assert.equal(putCalls.length, 0, 'clicking 全部同步到账号 MUST NOT fire PUT before confirmation');

    tree = listHarness.render(ConversationList, listProps);
    panel = collectElements(tree, (el) => el.props?.['data-legacy-archive-panel'] === 'true')[0];
    const confirmBox = collectElements(panel, (el) => el.props?.['data-legacy-sync-all-confirm'] === 'true')[0];
    assert.ok(confirmBox, 'explicit confirmation warning must appear for 全部同步到账号');
    assert.ok(textOf(confirmBox).includes('其他设备已恢复'));

    // Clicking "取消" closes confirm dialog with ZERO PUT!
    const cancelBtn = collectElements(confirmBox, (el) => el.type === 'button' && textOf(el).trim() === '取消')[0];
    cancelBtn.props.onClick();
    assert.equal(putCalls.length, 0);
    tree = listHarness.render(ConversationList, listProps);
    assert.equal(collectElements(tree, (el) => el.props?.['data-legacy-sync-all-confirm'] === 'true').length, 0);

    // Re-open confirm and explicitly click "确认全部同步到账号" -> sends PUT and clears legacyPendingIds
    const syncAllBtn2 = collectElements(tree, (el) => el.type === 'button' && textOf(el).trim() === '全部同步到账号')[0];
    syncAllBtn2.props.onClick();
    tree = listHarness.render(ConversationList, listProps);
    const confirmGoBtn = collectElements(tree, (el) => el.type === 'button' && textOf(el).trim() === '确认全部同步到账号')[0];
    assert.ok(confirmGoBtn);
    await confirmGoBtn.props.onClick();
    await flushMicrotasks();
    s2Api = h2.render(m2.exports.useConversationArchives, props1);
    assert.deepEqual(putCalls, [{ id: 'c-unobserved-local', archived: true }]);
    assert.equal(s2Api.legacyPendingIds.size, 0);
    assert.ok(s2Api.syncedArchivedIds.has('c-unobserved-local'));
    assert.equal(legacyKeyMutations, 0);
    assert.equal(lsStore.get(LEGACY_KEY), legacyPayload);

    listHarness.unmount();
    h2.unmount();
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
  }
});

test('R2 Finding 4: Real Web ConversationList fences stale-account delete (no cross-account refresh/nav) and invalidates pre-delete in-flight GET /conversations', async () => {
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
  let currentUser = { id: 'u1' };
  const navigatedTo = [];
  let refreshArchiveCalls = 0;

  let inFlightListResolve = null;
  let inFlightListSignal = null;
  let listFetchCount = 0;
  let u1DeleteResolve = null;
  let deleteMode = 'immediate';

  const origWindow = globalThis.window;
  const origDoc = globalThis.document;
  const origFetch = globalThis.fetch;
  const origConfirm = globalThis.confirm;

  globalThis.confirm = () => true;
  globalThis.window = {
    location: { origin: 'https://flops.example.test' },
    innerWidth: 1280,
    innerHeight: 800,
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    setTimeout: () => 1,
    clearTimeout: () => {},
    matchMedia: () => ({ matches: true }),
    open() {},
  };
  globalThis.document = { body: {}, addEventListener() {}, removeEventListener() {} };

  globalThis.fetch = async (url, init = {}) => {
    const u = String(url);
    const method = (init.method || 'GET').toUpperCase();
    if (u.endsWith('/api/conversations') && method === 'GET') {
      listFetchCount += 1;
      if (currentUser.id === 'u1' && listFetchCount === 1) {
        inFlightListSignal = init.signal;
        return new Promise((resolve) => {
          inFlightListResolve = () => resolve({
            ok: true,
            status: 200,
            json: async () => [
              { id: 'c-del', title: 'To Delete', updated_at: '2026-12-15T10:00:00Z' },
              { id: 'c-keep', title: 'Keep Me', updated_at: '2026-12-15T09:00:00Z' },
            ],
          });
        });
      }
      if (currentUser.id === 'u2') {
        return {
          ok: true,
          status: 200,
          json: async () => [{ id: 'u2-chat', title: 'U2 Safe Chat', updated_at: '2026-12-15T11:00:00Z' }],
        };
      }
      return {
        ok: true,
        status: 200,
        json: async () => [{ id: 'c-keep', title: 'Keep Me', updated_at: '2026-12-15T09:00:00Z' }],
      };
    }
    if (u.includes('/api/conversations/') && method === 'DELETE') {
      if (deleteMode === 'hold') {
        return new Promise((resolve) => {
          u1DeleteResolve = () => resolve({ ok: true, status: 200, json: async () => ({ ok: true }) });
        });
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
    if (u.includes('/api/conversations/inbox/stream')) {
      return { ok: true, status: 200, body: { getReader: () => ({ read: () => new Promise(() => {}) }) } };
    }
    return { ok: true, status: 200, json: async () => [] };
  };

  const Dummy = () => null;
  const mod = { exports: {} };
  new Function('require', 'module', 'exports', 'React', built.outputFiles[0].text)(
    (spec) => {
      if (spec === 'react') return { __esModule: true, default: harness.ReactMock, ...harness.ReactMock };
      if (spec === 'react-dom') return { createPortal: (n) => n };
      if (spec === 'react-router-dom') return { useNavigate: () => (to) => navigatedTo.push(to) };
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
        return { useAuthContext: () => ({ authenticated: true, getAuthHeaders: () => ({ Authorization: `Bearer ${currentUser.id}` }), user: currentUser }) };
      }
      if (spec === '../context/DisplaySettingsContext.jsx') return { useDisplaySettings: () => ({ timeZone: 'UTC' }) };
      if (spec === '../utils/sidebarSnapshotCache.js') {
        return {
          readSidebarSnapshot: (uid) =>
            uid === 'u1'
              ? {
                  conversations: [
                    { id: 'c-del', title: 'To Delete', updated_at: '2026-12-15T10:00:00Z' },
                    { id: 'c-keep', title: 'Keep Me', updated_at: '2026-12-15T09:00:00Z' },
                  ],
                  projects: [],
                  foldersByProject: {},
                }
              : null,
          writeSidebarConversations: () => {},
          writeSidebarProjects: () => {},
          writeSidebarFoldersByProject: () => {},
          conversationListFingerprint: (l) => JSON.stringify((l || []).map((c) => c.id)),
          projectListFingerprint: () => 'p',
          foldersByProjectFingerprint: () => 'f',
        };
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
        return { decryptConvListTitles: (x) => x, notifyKConvCacheUpdated: () => {}, KCONV_CACHE_UPDATED_EVENT: 'k' };
      }
      if (spec === '../utils/subagentAccessEvents.js') {
        return { CONVERSATION_ACCESS_REQUEST_EVENT: 'a', CONVERSATION_TITLES_REQUEST_EVENT: 'b', SUBAGENT_CHILD_SPAWNED_EVENT: 'c' };
      }
      if (spec === '../flops-chat-ui') return { autoMintPreMintChildren: async () => 0, base64ToBytes: () => new Uint8Array() };
      if (spec === '../flops-chat-ui/backgroundTasks.js') return { reduceBackgroundTasks: (p) => p };
      if (spec === '../flops-chat-ui/UsageHoverTooltip.jsx') return { __esModule: true, default: ({ children }) => children };
      if (spec === '../utils/clientInstance.js') return { getFlopsClientInstanceId: () => 'i', withClientInstanceHeader: (h) => h };
      if (spec === '../utils/userTime.js') return { formatUserDateTime: () => 'now', userInstantEpoch: () => 0 };
      if (spec === '../utils/conversationTimeSort.js') return { filterAndSortArchivedByUpdatedAtDesc: () => [] };
      if (spec === './sidebarRowsModel.js') {
        return {
          buildSidebarRows: ({ conversations }) =>
            (conversations || []).map((c) => ({ type: 'conversation', key: `conv:${c.id}`, conv: c, archived: false })),
        };
      }
      return { __esModule: true, default: Dummy };
    },
    mod,
    mod.exports,
    harness.ReactMock,
  );
  const ConversationList = mod.exports.default;

  try {
    // 4A. In-flight GET /conversations started BEFORE DELETE c-del resolves AFTER DELETE -> MUST NOT resurrect c-del!
    let tree = harness.render(ConversationList, {
      activeConversationId: 'c-keep',
      archivedIds: new Set(),
      archiveSupported: true,
      canArchive: true,
      onRefreshArchives: () => { refreshArchiveCalls += 1; },
      onSetConversationArchived: async () => {},
    });
    assert.ok(inFlightListResolve, 'initial GET /conversations is in flight');
    const delBtns = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '删除对话');
    assert.ok(delBtns.length >= 2);
    await delBtns[0].props.onClick({ stopPropagation() {} });
    await flushMicrotasks();

    // Pre-delete in-flight GET must have been aborted/invalidated; even if its promise resolves now, c-del stays gone!
    assert.equal(inFlightListSignal?.aborted, true);
    inFlightListResolve();
    await flushMicrotasks();

    tree = harness.render(ConversationList, {
      activeConversationId: 'c-keep',
      archivedIds: new Set(),
      archiveSupported: true,
      canArchive: true,
      onRefreshArchives: () => { refreshArchiveCalls += 1; },
      onSetConversationArchived: async () => {},
    });
    assert.equal(textOf(tree).includes('To Delete'), false, 'in-flight pre-delete GET must NOT resurrect deleted row');
    assert.equal(textOf(tree).includes('Keep Me'), true);

    // 4B. Stale-account DELETE response resolves AFTER switching from u1 -> u2 -> ZERO refresh or navigation on u2!
    deleteMode = 'hold';
    const delKeepBtns = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '删除对话');
    const pendingDelete = delKeepBtns[0].props.onClick({ stopPropagation() {} });
    await flushMicrotasks();

    const refreshBeforeSwitch = refreshArchiveCalls;
    const navBeforeSwitch = navigatedTo.length;

    // Switch to u2 before u1's DELETE finishes
    currentUser = { id: 'u2' };
    harness.render(ConversationList, {
      activeConversationId: 'u2-chat',
      archivedIds: new Set(),
      archiveSupported: true,
      canArchive: true,
      onRefreshArchives: () => { refreshArchiveCalls += 1; },
      onSetConversationArchived: async () => {},
    });
    await flushMicrotasks();

    // Now u1's DELETE returns 200 OK -> MUST NOT refresh u2's archives or navigate u2 to '/'!
    u1DeleteResolve?.();
    await pendingDelete;
    await flushMicrotasks();

    assert.equal(refreshArchiveCalls, refreshBeforeSwitch, 'stale u1 delete MUST NOT refresh u2 archives');
    assert.equal(navigatedTo.length, navBeforeSwitch, 'stale u1 delete MUST NOT navigate u2 away');

    harness.unmount();
  } finally {
    globalThis.confirm = origConfirm;
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
  }
});

test('R2 Finding 2: Real ConversationList + createConversationArchiveSync does NOT navigate while cross-epoch confirm GET returns 503, and navigates ONLY once retry confirms 200', async () => {
  const { createArchiveHttpError, createConversationArchiveSync } = await import(
    path.resolve(process.cwd(), 'src/utils/conversationArchiveSync.js')
  );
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
  const navigatedTo = [];
  let reads = 0;
  let releaseRetryGet = null;
  let latestSyncState = { archiveIds: [], archivedIds: new Set(), supported: false };

  const sync = createConversationArchiveSync({
    request: async (change) => {
      if (!change) {
        reads += 1;
        if (reads === 1) return { conversation_ids: [], epoch: 'e1', seq: 5 };
        if (reads === 2) throw createArchiveHttpError(503, 'Service Unavailable');
        return new Promise((resolve) => {
          releaseRetryGet = () => resolve({ conversation_ids: ['c1'], epoch: 'e2', seq: 2 });
        });
      }
      return { conversation_ids: ['c1'], epoch: 'e2', seq: 2 };
    },
    onChange: (st) => { latestSyncState = st; },
    onError: () => {},
    confirmRetryDelaysMs: [5, 5],
  });
  await sync.start();

  const origWindow = globalThis.window;
  const origDoc = globalThis.document;
  const origFetch = globalThis.fetch;

  globalThis.window = {
    location: { origin: 'https://flops.example.test' },
    innerWidth: 1280,
    innerHeight: 800,
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    setTimeout: () => 1,
    clearTimeout: () => {},
    matchMedia: () => ({ matches: true }),
    open() {},
  };
  globalThis.document = { body: {}, addEventListener() {}, removeEventListener() {} };
  globalThis.fetch = async (url) => {
    if (String(url).includes('/api/conversations/inbox/stream')) {
      return { ok: true, status: 200, body: { getReader: () => ({ read: () => new Promise(() => {}) }) } };
    }
    return {
      ok: true,
      status: 200,
      json: async () => [
        { id: 'c1', title: 'First', updated_at: '2026-12-15T10:00:00Z' },
        { id: 'c2', title: 'Second', updated_at: '2026-12-15T09:00:00Z' },
      ],
    };
  };

  const Dummy = () => null;
  const mod = { exports: {} };
  new Function('require', 'module', 'exports', 'React', built.outputFiles[0].text)(
    (spec) => {
      if (spec === 'react') return { __esModule: true, default: harness.ReactMock, ...harness.ReactMock };
      if (spec === 'react-dom') return { createPortal: (n) => n };
      if (spec === 'react-router-dom') return { useNavigate: () => (to) => navigatedTo.push(to) };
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
        return { useAuthContext: () => ({ authenticated: true, getAuthHeaders: () => ({ Authorization: 'Bearer t1' }), user: { id: 'u1' } }) };
      }
      if (spec === '../context/DisplaySettingsContext.jsx') return { useDisplaySettings: () => ({ timeZone: 'UTC' }) };
      if (spec === '../utils/sidebarSnapshotCache.js') {
        return {
          readSidebarSnapshot: () => ({
            conversations: [
              { id: 'c1', title: 'First', updated_at: '2026-12-15T10:00:00Z' },
              { id: 'c2', title: 'Second', updated_at: '2026-12-15T09:00:00Z' },
            ],
            projects: [],
            foldersByProject: {},
          }),
          writeSidebarConversations: () => {},
          writeSidebarProjects: () => {},
          writeSidebarFoldersByProject: () => {},
          conversationListFingerprint: (l) => JSON.stringify((l || []).map((c) => c.id)),
          projectListFingerprint: () => 'p',
          foldersByProjectFingerprint: () => 'f',
        };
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
        return { decryptConvListTitles: (x) => x, notifyKConvCacheUpdated: () => {}, KCONV_CACHE_UPDATED_EVENT: 'k' };
      }
      if (spec === '../utils/subagentAccessEvents.js') {
        return { CONVERSATION_ACCESS_REQUEST_EVENT: 'a', CONVERSATION_TITLES_REQUEST_EVENT: 'b', SUBAGENT_CHILD_SPAWNED_EVENT: 'c' };
      }
      if (spec === '../flops-chat-ui') return { autoMintPreMintChildren: async () => 0, base64ToBytes: () => new Uint8Array() };
      if (spec === '../flops-chat-ui/backgroundTasks.js') return { reduceBackgroundTasks: (p) => p };
      if (spec === '../flops-chat-ui/UsageHoverTooltip.jsx') return { __esModule: true, default: ({ children }) => children };
      if (spec === '../utils/clientInstance.js') return { getFlopsClientInstanceId: () => 'i', withClientInstanceHeader: (h) => h };
      if (spec === '../utils/userTime.js') return { formatUserDateTime: () => 'now', userInstantEpoch: () => 0 };
      if (spec === '../utils/conversationTimeSort.js') return { filterAndSortArchivedByUpdatedAtDesc: () => [] };
      if (spec === './sidebarRowsModel.js') {
        return {
          buildSidebarRows: ({ conversations }) =>
            (conversations || []).map((c) => ({ type: 'conversation', key: `conv:${c.id}`, conv: c, archived: false })),
        };
      }
      return { __esModule: true, default: Dummy };
    },
    mod,
    mod.exports,
    harness.ReactMock,
  );
  const ConversationList = mod.exports.default;

  try {
    const tree = harness.render(ConversationList, {
      activeConversationId: 'c1',
      archivedIds: latestSyncState.archivedIds,
      archiveSupported: true,
      canArchive: true,
      onSetConversationArchived: (id, archived) => sync.setArchived(id, archived),
    });
    const archiveBtns = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '归档');
    archiveBtns[0].props.onClick({ stopPropagation() {} });

    // Wait for PUT (e2 seq=2) + confirm GET #1 (503) + retry GET #2 to be in flight
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(reads, 3);
    assert.ok(latestSyncState.archivedIds.has('c1'), 'optimistic archive state stays projected during 503 retry');
    assert.deepEqual(navigatedTo, [], 'MUST NOT navigate while confirmation GET returned 503');

    // Release retry GET #2 (200 e2 seq=2) -> NOW navigates to /c/c2!
    releaseRetryGet?.();
    await flushMicrotasks();
    assert.deepEqual(navigatedTo, ['/c/c2']);

    sync.dispose();
    harness.unmount();

    // R3 Finding 1 real component sequence: e1/5 -> PUT e2/2 -> confirm GET superseded by refresh ->
    // confirm GET returns e2/2, refresh returns 503 (and retry 503) -> MUST NOT navigate & target stays unconfirmed!
    const nav2 = [];
    let latestState2 = { archiveIds: [], archivedIds: new Set(), unconfirmedIds: new Set(), supported: false };
    let r3Reads = 0;
    let resolveConfirmGet2 = null;
    let rejectSupersedingGet3 = null;
    const sync2 = createConversationArchiveSync({
      request: async (change) => {
        if (!change) {
          r3Reads += 1;
          if (r3Reads === 1) return { conversation_ids: [], epoch: 'e1', seq: 5 };
          if (r3Reads === 2) {
            return new Promise((resolve) => {
              resolveConfirmGet2 = () => resolve({ conversation_ids: ['c1'], epoch: 'e2', seq: 2 });
            });
          }
          if (r3Reads === 3) {
            return new Promise((_, reject) => {
              rejectSupersedingGet3 = () => reject(createArchiveHttpError(503, 'Service Unavailable'));
            });
          }
          throw createArchiveHttpError(503, 'Service Unavailable');
        }
        return { conversation_ids: ['c1'], epoch: 'e2', seq: 2 };
      },
      onChange: (st) => { latestState2 = st; },
      onError: () => {},
      confirmRetryDelaysMs: [5],
    });
    await sync2.start();

    const harness2 = createHookHarness();
    const mod2 = { exports: {} };
    new Function('require', 'module', 'exports', 'React', built.outputFiles[0].text)(
      (spec) => {
        if (spec === 'react') return { __esModule: true, default: harness2.ReactMock, ...harness2.ReactMock };
        if (spec === 'react-dom') return { createPortal: (n) => n };
        if (spec === 'react-router-dom') return { useNavigate: () => (to) => nav2.push(to) };
        if (spec === '@tanstack/react-virtual') {
          return {
            useVirtualizer: ({ count }) => ({
              getTotalSize: () => count * 44,
              getVirtualItems: () => Array.from({ length: count }, (_, index) => ({ index, key: index, start: index * 44, size: 44 })),
              measureElement: () => {},
            }),
          };
        }
        if (spec === 'lucide-react') return new Proxy({}, { get: (_t, prop) => (p) => ({ type: `Icon:${String(prop)}`, props: p }) });
        if (spec === '../userSystem/app/index.js') return { useAuthContext: () => ({ authenticated: true, getAuthHeaders: () => ({ Authorization: 'Bearer t1' }), user: { id: 'u1' } }) };
        if (spec === '../context/DisplaySettingsContext.jsx') return { useDisplaySettings: () => ({ timeZone: 'UTC' }) };
        if (spec === '../utils/sidebarSnapshotCache.js') {
          return {
            readSidebarSnapshot: () => ({
              conversations: [
                { id: 'c1', title: 'First', updated_at: '2026-12-15T10:00:00Z' },
                { id: 'c2', title: 'Second', updated_at: '2026-12-15T09:00:00Z' },
              ],
              projects: [],
              foldersByProject: {},
            }),
            writeSidebarConversations: () => {},
            writeSidebarProjects: () => {},
            writeSidebarFoldersByProject: () => {},
            conversationListFingerprint: (l) => JSON.stringify((l || []).map((c) => c.id)),
            projectListFingerprint: () => 'p',
            foldersByProjectFingerprint: () => 'f',
          };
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
        if (spec === '../utils/convTitleDecrypt.js') return { decryptConvListTitles: (x) => x, notifyKConvCacheUpdated: () => {}, KCONV_CACHE_UPDATED_EVENT: 'k' };
        if (spec === '../utils/subagentAccessEvents.js') return { CONVERSATION_ACCESS_REQUEST_EVENT: 'a', CONVERSATION_TITLES_REQUEST_EVENT: 'b', SUBAGENT_CHILD_SPAWNED_EVENT: 'c' };
        if (spec === '../flops-chat-ui') return { autoMintPreMintChildren: async () => 0, base64ToBytes: () => new Uint8Array() };
        if (spec === '../flops-chat-ui/backgroundTasks.js') return { reduceBackgroundTasks: (p) => p };
        if (spec === '../flops-chat-ui/UsageHoverTooltip.jsx') return { __esModule: true, default: ({ children }) => children };
        if (spec === '../utils/clientInstance.js') return { getFlopsClientInstanceId: () => 'i', withClientInstanceHeader: (h) => h };
        if (spec === '../utils/userTime.js') return { formatUserDateTime: () => 'now', userInstantEpoch: () => 0 };
        if (spec === '../utils/conversationTimeSort.js') return { filterAndSortArchivedByUpdatedAtDesc: () => [] };
        if (spec === './sidebarRowsModel.js') {
          return {
            buildSidebarRows: ({ conversations }) =>
              (conversations || []).map((c) => ({ type: 'conversation', key: `conv:${c.id}`, conv: c, archived: false })),
          };
        }
        return { __esModule: true, default: Dummy };
      },
      mod2,
      mod2.exports,
      harness2.ReactMock,
    );
    const List2 = mod2.exports.default;
    const tree2 = harness2.render(List2, {
      activeConversationId: 'c1',
      archivedIds: latestState2.archivedIds,
      archiveSupported: true,
      canArchive: true,
      onSetConversationArchived: (id, archived) => sync2.setArchived(id, archived),
    });
    const archBtn2 = collectElements(tree2, (el) => el.type === 'button' && el.props['aria-label'] === '归档')[0];
    archBtn2.props.onClick({ stopPropagation() {} });
    await flushMicrotasks();
    assert.equal(r3Reads, 2);

    // Supersede confirm GET #2 with another refresh (#3)
    const ext = sync2.refresh({ silentOnError: true }).catch(() => null);
    await flushMicrotasks();
    assert.equal(r3Reads, 3);

    resolveConfirmGet2?.();
    await flushMicrotasks();
    rejectSupersedingGet3?.();
    await ext;
    await new Promise((r) => setTimeout(r, 30));

    assert.deepEqual(nav2, [], 'R3 Finding 1: MUST NOT navigate when superseding refresh 503 fails confirmation');
    assert.ok(latestState2.archivedIds.has('c1'), 'R3 Finding 1: target MUST NOT vanish from archiveIds');
    assert.ok(latestState2.unconfirmedIds.has('c1'), 'R3 Finding 1: target MUST stay in unconfirmedIds');

    sync2.dispose();
    harness2.unmount();
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
  }
});

test('R4 Findings 1 & 3: Real ConversationList blocks navigation on same-epoch SSE conflict (e1/5 -> PUT e1/6 -> SSE e1/7) and enforces account-scoped one-shot expandArchivedRequest', async () => {
  const { createConversationArchiveSync } = await import(
    path.resolve(process.cwd(), 'src/utils/conversationArchiveSync.js')
  );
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

  const origWindow = globalThis.window;
  const origDoc = globalThis.document;
  const origFetch = globalThis.fetch;

  let currentUser = { id: 'u1' };
  const navigatedTo = [];
  let resolvePut = null;
  let latestSync = { archiveIds: [], archivedIds: new Set(), unconfirmedIds: new Set(), supported: false };
  const syncErrors = [];

  const sync = createConversationArchiveSync({
    request: async (change) => {
      if (!change) return { conversation_ids: [], epoch: 'e1', seq: 5 };
      return new Promise((resolve) => {
        resolvePut = () => resolve({ conversation_ids: ['c1'], epoch: 'e1', seq: 6 });
      });
    },
    onChange: (st) => { latestSync = st; },
    onError: (e) => { syncErrors.push(e); },
  });
  await sync.start();

  globalThis.window = {
    location: { origin: 'https://flops.example.test' },
    innerWidth: 1280,
    innerHeight: 800,
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    setTimeout: () => 1,
    clearTimeout: () => {},
    matchMedia: () => ({ matches: true }),
    open() {},
  };
  globalThis.document = { body: {}, addEventListener() {}, removeEventListener() {} };
  globalThis.fetch = async (url) => {
    if (String(url).includes('/api/conversations/inbox/stream')) {
      return { ok: true, status: 200, body: { getReader: () => ({ read: () => new Promise(() => {}) }) } };
    }
    return {
      ok: true,
      status: 200,
      json: async () =>
        currentUser.id === 'u1'
          ? [
              { id: 'c1', title: 'U1 First', updated_at: '2026-12-15T10:00:00Z' },
              { id: 'c2', title: 'U1 Second', updated_at: '2026-12-15T09:00:00Z' },
              { id: 'u1-leg', title: 'U1 Secret Legacy', updated_at: '2026-12-15T08:00:00Z' },
            ]
          : [
              { id: 'u2-act', title: 'U2 Active', updated_at: '2026-12-15T11:00:00Z' },
              { id: 'u2-leg', title: 'U2 Secret Legacy', updated_at: '2026-12-15T08:00:00Z' },
            ],
    };
  };

  const harness = createHookHarness();
  const Dummy = () => null;
  const mod = { exports: {} };
  new Function('require', 'module', 'exports', 'React', built.outputFiles[0].text)(
    (spec) => {
      if (spec === 'react') return { __esModule: true, default: harness.ReactMock, ...harness.ReactMock };
      if (spec === 'react-dom') return { createPortal: (n) => n };
      if (spec === 'react-router-dom') return { useNavigate: () => (to) => navigatedTo.push(to) };
      if (spec === '@tanstack/react-virtual') {
        return {
          useVirtualizer: ({ count }) => ({
            getTotalSize: () => count * 44,
            getVirtualItems: () => Array.from({ length: count }, (_, index) => ({ index, key: index, start: index * 44, size: 44 })),
            measureElement: () => {},
          }),
        };
      }
      if (spec === 'lucide-react') return new Proxy({}, { get: (_t, prop) => (p) => ({ type: `Icon:${String(prop)}`, props: p }) });
      if (spec === '../userSystem/app/index.js') return { useAuthContext: () => ({ authenticated: true, getAuthHeaders: () => ({ Authorization: `Bearer ${currentUser.id}` }), user: currentUser }) };
      if (spec === '../context/DisplaySettingsContext.jsx') return { useDisplaySettings: () => ({ timeZone: 'UTC' }) };
      if (spec === '../utils/sidebarSnapshotCache.js') {
        return {
          readSidebarSnapshot: (uid) =>
            uid === 'u1'
              ? {
                  conversations: [
                    { id: 'c1', title: 'U1 First', updated_at: '2026-12-15T10:00:00Z' },
                    { id: 'c2', title: 'U1 Second', updated_at: '2026-12-15T09:00:00Z' },
                    { id: 'u1-leg', title: 'U1 Secret Legacy', updated_at: '2026-12-15T08:00:00Z' },
                  ],
                  projects: [],
                  foldersByProject: {},
                }
              : {
                  conversations: [
                    { id: 'u2-act', title: 'U2 Active', updated_at: '2026-12-15T11:00:00Z' },
                    { id: 'u2-leg', title: 'U2 Secret Legacy', updated_at: '2026-12-15T08:00:00Z' },
                  ],
                  projects: [],
                  foldersByProject: {},
                },
          writeSidebarConversations: () => {},
          writeSidebarProjects: () => {},
          writeSidebarFoldersByProject: () => {},
          conversationListFingerprint: (l) => JSON.stringify((l || []).map((c) => c.id)),
          projectListFingerprint: () => 'p',
          foldersByProjectFingerprint: () => 'f',
        };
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
      if (spec === '../utils/convTitleDecrypt.js') return { decryptConvListTitles: (x) => x, notifyKConvCacheUpdated: () => {}, KCONV_CACHE_UPDATED_EVENT: 'k' };
      if (spec === '../utils/subagentAccessEvents.js') return { CONVERSATION_ACCESS_REQUEST_EVENT: 'a', CONVERSATION_TITLES_REQUEST_EVENT: 'b', SUBAGENT_CHILD_SPAWNED_EVENT: 'c' };
      if (spec === '../flops-chat-ui') return { autoMintPreMintChildren: async () => 0, base64ToBytes: () => new Uint8Array() };
      if (spec === '../flops-chat-ui/backgroundTasks.js') return { reduceBackgroundTasks: (p) => p };
      if (spec === '../flops-chat-ui/UsageHoverTooltip.jsx') return { __esModule: true, default: ({ children }) => children };
      if (spec === '../utils/clientInstance.js') return { getFlopsClientInstanceId: () => 'i', withClientInstanceHeader: (h) => h };
      if (spec === '../utils/userTime.js') return { formatUserDateTime: () => 'now', userInstantEpoch: () => 0 };
      if (spec === '../utils/conversationTimeSort.js') {
        return { filterAndSortArchivedByUpdatedAtDesc: (list, ids) => (list || []).filter((c) => ids.has(String(c.id))) };
      }
      if (spec === './sidebarRowsModel.js') {
        return {
          buildSidebarRows: ({ conversations, archivedIds }) =>
            (conversations || []).filter((c) => !archivedIds.has(String(c.id))).map((c) => ({ type: 'conversation', key: `conv:${c.id}`, conv: c, archived: false })),
        };
      }
      return { __esModule: true, default: Dummy };
    },
    mod,
    mod.exports,
    harness.ReactMock,
  );
  const ConversationList = mod.exports.default;

  try {
    // R4 Finding 1: Real ConversationList blocks navigation when same-epoch SSE e1/7 negates in-flight PUT e1/6
    let tree = harness.render(ConversationList, {
      activeConversationId: 'c1',
      archivedIds: latestSync.archivedIds,
      syncedArchivedIds: latestSync.archivedIds,
      legacyPendingIds: new Set(['u1-leg']),
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      onSetConversationArchived: (id, archived) => sync.setArchived(id, archived),
    });
    const archBtn = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '归档')[0];
    archBtn.props.onClick({ stopPropagation() {} });
    await flushMicrotasks();

    sync.receive({ conversation_ids: [], epoch: 'e1', seq: 7 }, { connectionId: 1 });
    resolvePut?.();
    await flushMicrotasks();

    assert.deepEqual(navigatedTo, [], 'MUST NOT navigate on same-epoch SSE conflict');
    assert.equal(syncErrors.length, 1);
    assert.equal(syncErrors[0].authoritativeConflict, true);
    assert.equal(latestSync.unconfirmedIds.size, 0);

    // R4 Finding 3: Account-scoped one-shot expandArchivedRequest!
    const u1Key = 'https://flops.example.test|/api|u1';
    const u2Key = 'https://flops.example.test|/api|u2';
    const consumedIds = [];
    let reqState = null;
    const consume = (id) => {
      consumedIds.push(id);
      if (reqState && reqState.id === id) reqState = null;
    };

    // 3A. Normal click on u1 reliably opens archived view and consumes the one-shot request!
    reqState = { id: 1, accountKey: u1Key };
    harness.render(ConversationList, {
      activeConversationId: 'c1',
      archivedIds: new Set(['u1-leg']),
      syncedArchivedIds: new Set(),
      legacyPendingIds: new Set(['u1-leg']),
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      expandArchivedRequest: reqState,
      onConsumeExpandArchivedRequest: consume,
    });
    assert.deepEqual(consumedIds, [1]);
    assert.equal(reqState, null);

    tree = harness.render(ConversationList, {
      activeConversationId: 'c1',
      archivedIds: new Set(['u1-leg']),
      syncedArchivedIds: new Set(),
      legacyPendingIds: new Set(['u1-leg']),
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      expandArchivedRequest: reqState,
      onConsumeExpandArchivedRequest: consume,
    });
    assert.ok(collectElements(tree, (el) => el.props?.['data-legacy-archive-panel'] === 'true').length === 1);

    // Close archived view back to normal sidebar
    const closeBtn = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '关闭已归档列表')[0];
    closeBtn.props.onClick();

    // 3B. canOpenArchivedView flips false -> true after close (and even if stale req id=1 were re-passed) -> MUST NOT auto-open!
    harness.render(ConversationList, {
      activeConversationId: 'c1',
      archivedIds: new Set(['u1-leg']),
      syncedArchivedIds: new Set(),
      legacyPendingIds: new Set(['u1-leg']),
      archiveSupported: false,
      canArchive: false,
      canOpenArchivedView: false,
      expandArchivedRequest: { id: 1, accountKey: u1Key },
      onConsumeExpandArchivedRequest: consume,
    });
    tree = harness.render(ConversationList, {
      activeConversationId: 'c1',
      archivedIds: new Set(['u1-leg']),
      syncedArchivedIds: new Set(),
      legacyPendingIds: new Set(['u1-leg']),
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      expandArchivedRequest: { id: 1, accountKey: u1Key },
      onConsumeExpandArchivedRequest: consume,
    });
    assert.equal(textOf(tree).includes('U1 Secret Legacy'), false, 'MUST NOT auto-reopen archived view when canOpenArchivedView flips false -> true');

    // 3C. Switch to u2 while a stale u1 request (id=2) exists, and u2 flips canOpenArchivedView false -> true ->
    // MUST invalidate stale u1 request and NEVER auto-open u2's legacy titles!
    currentUser = { id: 'u2' };
    reqState = { id: 2, accountKey: u1Key };
    harness.render(ConversationList, {
      activeConversationId: 'u2-act',
      archivedIds: new Set(['u2-leg']),
      syncedArchivedIds: new Set(),
      legacyPendingIds: new Set(['u2-leg']),
      archiveSupported: false,
      canArchive: false,
      canOpenArchivedView: false,
      expandArchivedRequest: reqState,
      onConsumeExpandArchivedRequest: consume,
    });
    tree = harness.render(ConversationList, {
      activeConversationId: 'u2-act',
      archivedIds: new Set(['u2-leg']),
      syncedArchivedIds: new Set(),
      legacyPendingIds: new Set(['u2-leg']),
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      expandArchivedRequest: reqState,
      onConsumeExpandArchivedRequest: consume,
    });
    assert.equal(textOf(tree).includes('U2 Secret Legacy'), false, 'u1 stale request MUST NOT auto-open u2 legacy titles');

    // 3D. Request sent while canOpenArchivedView is false on u2 (id=3) -> consumed immediately, later false -> true MUST NOT auto-open!
    reqState = { id: 3, accountKey: u2Key };
    harness.render(ConversationList, {
      activeConversationId: 'u2-act',
      archivedIds: new Set(['u2-leg']),
      syncedArchivedIds: new Set(),
      legacyPendingIds: new Set(['u2-leg']),
      archiveSupported: false,
      canArchive: false,
      canOpenArchivedView: false,
      expandArchivedRequest: reqState,
      onConsumeExpandArchivedRequest: consume,
    });
    assert.equal(reqState, null);
    tree = harness.render(ConversationList, {
      activeConversationId: 'u2-act',
      archivedIds: new Set(['u2-leg']),
      syncedArchivedIds: new Set(),
      legacyPendingIds: new Set(['u2-leg']),
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      expandArchivedRequest: reqState,
      onConsumeExpandArchivedRequest: consume,
    });
    assert.equal(textOf(tree).includes('U2 Secret Legacy'), false, 'request created while canOpenArchivedView=false MUST NOT replay later');

    // 3E. Genuine click on u2 (id=4) while canOpenArchivedView=true reliably opens u2's archived view!
    reqState = { id: 4, accountKey: u2Key };
    harness.render(ConversationList, {
      activeConversationId: 'u2-act',
      archivedIds: new Set(['u2-leg']),
      syncedArchivedIds: new Set(),
      legacyPendingIds: new Set(['u2-leg']),
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      expandArchivedRequest: reqState,
      onConsumeExpandArchivedRequest: consume,
    });
    tree = harness.render(ConversationList, {
      activeConversationId: 'u2-act',
      archivedIds: new Set(['u2-leg']),
      syncedArchivedIds: new Set(),
      legacyPendingIds: new Set(['u2-leg']),
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      expandArchivedRequest: reqState,
      onConsumeExpandArchivedRequest: consume,
    });
    assert.ok(textOf(tree).includes('U2 Secret Legacy'), 'genuine click on u2 opens u2 archived view');

    sync.dispose();
    harness.unmount();

    // R5 UI test: e1/5 ['c1'] -> unarchive PUT e2/2 [] -> confirm GET e3/0 [] ->
    // Real ConversationList keeps c1 hidden in archived view with item-level "待确认" badge + "对账" button,
    // and clicking "对账" when server returns authoritative e2/2 [] clears badge & restores c1!
    let r5Reads = 0;
    let r5ReconcileReady = false;
    let r5State = { archiveIds: [], archivedIds: new Set(), unconfirmedIds: new Set(), supported: false };
    const r5Sync = createConversationArchiveSync({
      request: async (change) => {
        if (!change) {
          r5Reads += 1;
          if (r5Reads === 1) return { conversation_ids: ['c1'], epoch: 'e1', seq: 5 };
          if (!r5ReconcileReady) return { conversation_ids: [], epoch: 'e3', seq: 0 };
          return { conversation_ids: [], epoch: 'e2', seq: 2 };
        }
        return { conversation_ids: [], epoch: 'e2', seq: 2 };
      },
      onChange: (st) => { r5State = st; },
      onError: () => {},
      confirmRetryDelaysMs: [2],
    });
    await r5Sync.start();
    await assert.rejects(() => r5Sync.setArchived('c1', false), (err) => err.confirmationPending === true);
    assert.ok(r5State.archivedIds.has('c1'), 'R5: c1 stays hidden in archiveIds despite e3/0');
    assert.ok(r5State.unconfirmedIds.has('c1'));

    currentUser = { id: 'u1' };
    const h5 = createHookHarness();
    const m5 = { exports: {} };
    new Function('require', 'module', 'exports', 'React', built.outputFiles[0].text)(
      (spec) => {
        if (spec === 'react') return { __esModule: true, default: h5.ReactMock, ...h5.ReactMock };
        if (spec === 'react-dom') return { createPortal: (n) => n };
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
        if (spec === 'lucide-react') return new Proxy({}, { get: (_t, prop) => (p) => ({ type: `Icon:${String(prop)}`, props: p }) });
        if (spec === '../userSystem/app/index.js') return { useAuthContext: () => ({ authenticated: true, getAuthHeaders: () => ({ Authorization: `Bearer ${currentUser.id}` }), user: currentUser }) };
        if (spec === '../context/DisplaySettingsContext.jsx') return { useDisplaySettings: () => ({ timeZone: 'UTC' }) };
        if (spec === '../utils/sidebarSnapshotCache.js') {
          return {
            readSidebarSnapshot: () => ({
              conversations: [
                { id: 'c1', title: 'Hidden Target', updated_at: '2026-12-15T10:00:00Z' },
                { id: 'c2', title: 'Visible Active', updated_at: '2026-12-15T09:00:00Z' },
              ],
              projects: [],
              foldersByProject: {},
            }),
            writeSidebarConversations: () => {},
            writeSidebarProjects: () => {},
            writeSidebarFoldersByProject: () => {},
            conversationListFingerprint: (l) => JSON.stringify((l || []).map((c) => c.id)),
            projectListFingerprint: () => 'p',
            foldersByProjectFingerprint: () => 'f',
          };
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
        if (spec === '../utils/convTitleDecrypt.js') return { decryptConvListTitles: (x) => x, notifyKConvCacheUpdated: () => {}, KCONV_CACHE_UPDATED_EVENT: 'k' };
        if (spec === '../utils/subagentAccessEvents.js') return { CONVERSATION_ACCESS_REQUEST_EVENT: 'a', CONVERSATION_TITLES_REQUEST_EVENT: 'b', SUBAGENT_CHILD_SPAWNED_EVENT: 'c' };
        if (spec === '../flops-chat-ui') return { autoMintPreMintChildren: async () => 0, base64ToBytes: () => new Uint8Array() };
        if (spec === '../flops-chat-ui/backgroundTasks.js') return { reduceBackgroundTasks: (p) => p };
        if (spec === '../flops-chat-ui/UsageHoverTooltip.jsx') return { __esModule: true, default: ({ children }) => children };
        if (spec === '../utils/clientInstance.js') return { getFlopsClientInstanceId: () => 'i', withClientInstanceHeader: (h) => h };
        if (spec === '../utils/userTime.js') return { formatUserDateTime: () => 'now', userInstantEpoch: () => 0 };
        if (spec === '../utils/conversationTimeSort.js') {
          return { filterAndSortArchivedByUpdatedAtDesc: (list, ids) => (list || []).filter((c) => ids.has(String(c.id))) };
        }
        if (spec === './sidebarRowsModel.js') {
          return {
            buildSidebarRows: ({ conversations, archivedIds }) =>
              (conversations || []).filter((c) => !archivedIds.has(String(c.id))).map((c) => ({ type: 'conversation', key: `conv:${c.id}`, conv: c, archived: false })),
          };
        }
        return { __esModule: true, default: Dummy };
      },
      m5,
      m5.exports,
      h5.ReactMock,
    );
    const List5 = m5.exports.default;

    // Normal view: c1 MUST NOT be exposed in active list!
    let t5 = h5.render(List5, {
      activeConversationId: 'c2',
      archivedIds: r5State.archivedIds,
      syncedArchivedIds: r5State.archivedIds,
      unconfirmedArchiveIds: r5State.unconfirmedIds,
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      onRefreshArchives: () => r5Sync.refresh({ silentOnError: true }),
      onSetConversationArchived: (id, archived) => r5Sync.setArchived(id, archived),
    });
    assert.equal(textOf(t5).includes('Hidden Target'), false, 'R5: c1 must stay hidden in normal sidebar');

    // Open archived view -> c1 shows item-level "待确认" badge + clickable "对账" button!
    h5.render(List5, {
      activeConversationId: 'c2',
      archivedIds: r5State.archivedIds,
      syncedArchivedIds: r5State.archivedIds,
      unconfirmedArchiveIds: r5State.unconfirmedIds,
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      expandArchivedRequest: { id: 99, accountKey: u1Key },
      onConsumeExpandArchivedRequest: () => {},
      onRefreshArchives: () => r5Sync.refresh({ silentOnError: true }),
      onSetConversationArchived: (id, archived) => r5Sync.setArchived(id, archived),
    });
    t5 = h5.render(List5, {
      activeConversationId: 'c2',
      archivedIds: r5State.archivedIds,
      syncedArchivedIds: r5State.archivedIds,
      unconfirmedArchiveIds: r5State.unconfirmedIds,
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      onRefreshArchives: () => r5Sync.refresh({ silentOnError: true }),
      onSetConversationArchived: (id, archived) => r5Sync.setArchived(id, archived),
    });
    const unconfBadge = collectElements(t5, (el) => el.props?.['data-archive-unconfirmed-badge'] === 'true')[0];
    assert.ok(unconfBadge, 'R5: item-level 待确认 badge rendered');
    assert.ok(textOf(unconfBadge).includes('待确认'));
    const reconcileBtn = collectElements(unconfBadge, (el) => el.type === 'button' && el.props['aria-label'] === '重新对账归档状态')[0];
    assert.ok(reconcileBtn, 'R5: item-level 对账 button rendered');

    // Clicking "对账" once server returns authoritative e2/2 [] clears unconfirmed & restores c1!
    r5ReconcileReady = true;
    await reconcileBtn.props.onClick({ stopPropagation() {} });
    await flushMicrotasks();
    assert.equal(r5State.unconfirmedIds.size, 0);
    assert.equal(r5State.archivedIds.has('c1'), false);

    r5Sync.dispose();
    h5.unmount();
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
  }
});

test('R6 Unified Invariant: real Web useConversationArchives + ConversationList cold-start frame-0 persistence, account round-trip (u1->u2->u1), 422 retry preservation, and delete cleanup', async () => {
  const hookBuilt = await esbuild.build({
    entryPoints: [path.resolve(process.cwd(), 'src/hooks/useConversationArchives.js')],
    bundle: true,
    write: false,
    format: 'cjs',
    external: ['react'],
  });
  const listBuilt = await esbuild.build({
    entryPoints: [path.resolve(process.cwd(), 'src/components/ConversationList.jsx')],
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

  const lsMap = new Map();
  const mockLocalStorage = {
    get length() { return lsMap.size; },
    key(i) { return [...lsMap.keys()][i] ?? null; },
    getItem(k) { return lsMap.has(k) ? lsMap.get(k) : null; },
    setItem(k, v) { lsMap.set(String(k), String(v)); },
    removeItem(k) { lsMap.delete(String(k)); },
  };
  const origWindow = globalThis.window;
  const origDoc = globalThis.document;
  const origFetch = globalThis.fetch;
  const origConfirm = globalThis.confirm;

  globalThis.confirm = () => true;
  globalThis.window = {
    location: { origin: 'https://flops.example.test' },
    localStorage: mockLocalStorage,
    innerWidth: 1280,
    innerHeight: 800,
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    setTimeout: (fn, ms) => setTimeout(fn, Math.min(ms || 0, 5)),
    clearTimeout: (id) => clearTimeout(id),
    matchMedia: () => ({ matches: true }),
    open() {},
  };
  globalThis.document = {
    visibilityState: 'visible',
    body: {},
    addEventListener() {},
    removeEventListener() {},
  };

  let u1Mode = 'initial-e1';
  let holdNextU1Get = false;
  let releaseU1Get = null;
  let currentUser = { id: 'u1' };

  globalThis.fetch = async (url, init = {}) => {
    const u = String(url);
    const method = (init.method || 'GET').toUpperCase();
    const auth = String(init.headers?.Authorization || '');
    const isU2 = auth.includes('u2');

    if (u.endsWith('/api/user/conversation-archives') && method === 'GET') {
      if (isU2) {
        return { ok: true, status: 200, json: async () => ({ conversation_ids: [], epoch: 'eu2', seq: 1 }) };
      }
      if (holdNextU1Get) {
        holdNextU1Get = false;
        await new Promise((resolve) => { releaseU1Get = resolve; });
      }
      if (u1Mode === 'initial-e1') {
        return { ok: true, status: 200, json: async () => ({ conversation_ids: ['c1'], epoch: 'e1', seq: 5 }) };
      }
      return { ok: true, status: 200, json: async () => ({ conversation_ids: [], epoch: 'e3', seq: 0 }) };
    }
    if (u.includes('/api/user/conversation-archives/') && method === 'PUT') {
      if (u1Mode === 'put-422') {
        return { ok: false, status: 422, json: async () => ({ detail: 'Unprocessable' }) };
      }
      u1Mode = 'e3-empty';
      return { ok: true, status: 200, json: async () => ({ conversation_ids: [], epoch: 'e2', seq: 2 }) };
    }
    if (u.includes('/api/conversations/') && method === 'DELETE') {
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
    if (u.endsWith('/api/conversations') && method === 'GET') {
      return {
        ok: true,
        status: 200,
        json: async () => [
          { id: 'c1', title: 'Secret Archived', updated_at: '2026-12-15T10:00:00Z' },
          { id: 'c2', title: 'Normal Active', updated_at: '2026-12-15T09:00:00Z' },
        ],
      };
    }
    if (u.includes('/api/flowtask/')) return { ok: true, status: 200, json: async () => [] };
    if (u.includes('/api/conversations/inbox/stream')) return new Promise(() => {});
    return { ok: true, status: 200, json: async () => ({}) };
  };

  try {
    const h1 = createHookHarness();
    const m1 = { exports: {} };
    new Function('require', 'module', 'exports', hookBuilt.outputFiles[0].text)(
      (spec) => (spec === 'react' ? h1.ReactMock : {}),
      m1,
      m1.exports,
    );
    const { useConversationArchives, buildWebArchiveAccountKey } = m1.exports;
    const u1Key = buildWebArchiveAccountKey({ authenticated: true, userId: 'u1' });
    const u1PersistKey = `flops_archive_guard_v2:${encodeURIComponent(u1Key)}:${encodeURIComponent('c1')}`;

    const u1Props = {
      authenticated: true,
      userId: 'u1',
      getAuthHeaders: () => ({ Authorization: 'Bearer u1' }),
      ownedConversationIds: new Set(['c1', 'c2']),
    };
    const u2Props = {
      authenticated: true,
      userId: 'u2',
      getAuthHeaders: () => ({ Authorization: 'Bearer u2' }),
      ownedConversationIds: new Set(['u2-c1']),
    };

    // 1. Mount u1 -> initial e1/5 [c1] -> unarchive hits e2/2 + confirm GET e3/0 -> rejects confirmationPending
    let api = h1.render(useConversationArchives, u1Props);
    await flushMicrotasks();
    api = h1.render(useConversationArchives, u1Props);
    assert.ok(api.archivedIds.has('c1'));

    await assert.rejects(
      () => api.setConversationArchived('c1', false),
      (err) => err.confirmationPending === true && !err.authoritativeConflict,
    );
    api = h1.render(useConversationArchives, u1Props);
    assert.ok(api.archivedIds.has('c1'), 'u1 keeps c1 hidden after e3/0 exhaustion');
    assert.ok(api.unconfirmedArchiveIds.has('c1'), 'u1 marks c1 unconfirmed');
    assert.ok(lsMap.has(u1PersistKey), 'minimal unconfirmed guard persisted for u1');

    // 2. Switch u1 -> u2: frame 0 MUST NOT leak u1's guard!
    api = h1.render(useConversationArchives, u2Props);
    assert.equal(api.archivedIds.size, 0, 'u2 frame-0 has ZERO archived leak from u1');
    assert.equal(api.unconfirmedArchiveIds.size, 0, 'u2 frame-0 has ZERO unconfirmed leak from u1');
    await flushMicrotasks();
    api = h1.render(useConversationArchives, u2Props);
    assert.equal(api.archivedIds.size, 0);
    assert.equal(api.unconfirmedArchiveIds.size, 0);

    // 3. Cold-start / re-mount fresh hook instance for u1 with SLOW GET -> frame 0 SYNCHRONOUSLY restores protection!
    h1.unmount();
    holdNextU1Get = true;
    const hCold = createHookHarness();
    const mCold = { exports: {} };
    new Function('require', 'module', 'exports', hookBuilt.outputFiles[0].text)(
      (spec) => (spec === 'react' ? hCold.ReactMock : {}),
      mCold,
      mCold.exports,
    );
    // Synchronous frame 0 BEFORE GET finishes!
    let coldApi = hCold.render(mCold.exports.useConversationArchives, u1Props);
    assert.ok(coldApi.archivedIds.has('c1'), 'cold-start frame-0 synchronously hides c1 BEFORE GET resolves');
    assert.ok(coldApi.unconfirmedArchiveIds.has('c1'), 'cold-start frame-0 synchronously exposes unconfirmedArchiveIds');
    assert.equal(coldApi.canOpenArchivedView, true, 'archived view entry accessible on frame 0');

    // Release slow GET returning e3/0 [] -> protection still held!
    assert.ok(releaseU1Get, 'cold-start GET started');
    releaseU1Get();
    await flushMicrotasks();
    coldApi = hCold.render(mCold.exports.useConversationArchives, u1Props);
    assert.ok(coldApi.archivedIds.has('c1'));
    assert.ok(coldApi.unconfirmedArchiveIds.has('c1'));

    // 4. Queued retry fails 422 -> MUST preserve persisted protection!
    u1Mode = 'put-422';
    await assert.rejects(() => coldApi.setConversationArchived('c1', false), (e) => e.status === 422);
    coldApi = hCold.render(mCold.exports.useConversationArchives, u1Props);
    assert.ok(coldApi.archivedIds.has('c1'), '422 failure preserves hidden guard');
    assert.ok(coldApi.unconfirmedArchiveIds.has('c1'), '422 failure preserves unconfirmed guard');
    assert.ok(lsMap.has(u1PersistKey), '422 failure preserves persisted storage record');

    // 5. Real ConversationList: c1 stays hidden in active view, shows 待确认 badge in archived view,
    //    and real delete via handleDeleteConversation triggers onConversationDeleted -> cleans persisted guard!
    const hList = createHookHarness();
    const mList = { exports: {} };
    const Dummy = () => null;
    new Function('require', 'module', 'exports', 'React', listBuilt.outputFiles[0].text)(
      (spec) => {
        if (spec === 'react') return hList.ReactMock;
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
        if (spec === 'lucide-react') return new Proxy({}, { get: (_t, prop) => (p) => ({ type: `Icon:${String(prop)}`, props: p }) });
        if (spec === '../userSystem/app/index.js') return { useAuthContext: () => ({ authenticated: true, getAuthHeaders: () => ({ Authorization: `Bearer ${currentUser.id}` }), user: currentUser }) };
        if (spec === '../context/DisplaySettingsContext.jsx') return { useDisplaySettings: () => ({ timeZone: 'UTC' }) };
        if (spec === '../utils/sidebarSnapshotCache.js') {
          return {
            readSidebarSnapshot: () => ({
              conversations: [
                { id: 'c1', title: 'Secret Archived', updated_at: '2026-12-15T10:00:00Z' },
                { id: 'c2', title: 'Normal Active', updated_at: '2026-12-15T09:00:00Z' },
              ],
              projects: [],
              foldersByProject: {},
            }),
            writeSidebarConversations: () => {},
            writeSidebarProjects: () => {},
            writeSidebarFoldersByProject: () => {},
            conversationListFingerprint: (l) => JSON.stringify((l || []).map((c) => c.id)),
            projectListFingerprint: () => 'p',
            foldersByProjectFingerprint: () => 'f',
          };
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
        if (spec === '../utils/convTitleDecrypt.js') return { decryptConvListTitles: (x) => x, notifyKConvCacheUpdated: () => {}, KCONV_CACHE_UPDATED_EVENT: 'k' };
        if (spec === '../utils/subagentAccessEvents.js') return { CONVERSATION_ACCESS_REQUEST_EVENT: 'a', CONVERSATION_TITLES_REQUEST_EVENT: 'b', SUBAGENT_CHILD_SPAWNED_EVENT: 'c' };
        if (spec === '../flops-chat-ui') return { autoMintPreMintChildren: async () => 0, base64ToBytes: () => new Uint8Array() };
        if (spec === '../flops-chat-ui/backgroundTasks.js') return { reduceBackgroundTasks: (p) => p };
        if (spec === '../flops-chat-ui/UsageHoverTooltip.jsx') return { __esModule: true, default: ({ children }) => children };
        if (spec === '../utils/clientInstance.js') return { getFlopsClientInstanceId: () => 'i', withClientInstanceHeader: (h) => h };
        if (spec === '../utils/userTime.js') return { formatUserDateTime: () => 'now', userInstantEpoch: () => 0 };
        if (spec === '../utils/conversationTimeSort.js') {
          return { filterAndSortArchivedByUpdatedAtDesc: (list, ids) => (list || []).filter((c) => ids.has(String(c.id))) };
        }
        if (spec === './sidebarRowsModel.js') {
          return {
            buildSidebarRows: ({ conversations, archivedIds }) =>
              (conversations || []).filter((c) => !archivedIds.has(String(c.id))).map((c) => ({ type: 'conversation', key: `conv:${c.id}`, conv: c, archived: false })),
          };
        }
        return { __esModule: true, default: Dummy };
      },
      mList,
      mList.exports,
      hList.ReactMock,
    );
    const ListComp = mList.exports.default;
    // Active view: c1 MUST NOT appear in active rows, c2 has real delete button
    const deletedIds = [];
    const activeTree = hList.render(ListComp, {
      activeConversationId: 'c2',
      archivedIds: coldApi.archivedIds,
      syncedArchivedIds: coldApi.syncedArchivedIds,
      unconfirmedArchiveIds: coldApi.unconfirmedArchiveIds,
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      onRefreshArchives: coldApi.refreshArchives,
      onConversationDeleted: (id) => {
        deletedIds.push(id);
        coldApi.clearDeletedConversationArchive(id);
      },
      onSetConversationArchived: coldApi.setConversationArchived,
    });
    assert.equal(textOf(activeTree).includes('Secret Archived'), false, 'c1 hidden in active view');
    const delBtn = collectElements(activeTree, (el) => el.type === 'button' && el.props?.['aria-label'] === '删除对话')[0];
    assert.ok(delBtn, 'delete button rendered on active row');
    await delBtn.props.onClick({ stopPropagation() {} });
    await flushMicrotasks();
    assert.deepEqual(deletedIds, ['c2'], 'ConversationList handleDeleteConversation invokes onConversationDeleted');

    // Archived view: c1 renders item-level 待确认 badge + 对账 button
    hList.render(ListComp, {
      activeConversationId: 'c2',
      archivedIds: coldApi.archivedIds,
      syncedArchivedIds: coldApi.syncedArchivedIds,
      unconfirmedArchiveIds: coldApi.unconfirmedArchiveIds,
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      expandArchivedRequest: { id: 1, accountKey: u1Key },
      onConsumeExpandArchivedRequest: () => {},
      onRefreshArchives: coldApi.refreshArchives,
      onConversationDeleted: coldApi.clearDeletedConversationArchive,
      onSetConversationArchived: coldApi.setConversationArchived,
    });
    const archivedTree = hList.render(ListComp, {
      activeConversationId: 'c2',
      archivedIds: coldApi.archivedIds,
      syncedArchivedIds: coldApi.syncedArchivedIds,
      unconfirmedArchiveIds: coldApi.unconfirmedArchiveIds,
      archiveSupported: true,
      canArchive: true,
      canOpenArchivedView: true,
      onRefreshArchives: coldApi.refreshArchives,
      onConversationDeleted: coldApi.clearDeletedConversationArchive,
      onSetConversationArchived: coldApi.setConversationArchived,
    });
    const badge = collectElements(archivedTree, (el) => el.props?.['data-archive-unconfirmed-badge'] === 'true')[0];
    assert.ok(badge && textOf(badge).includes('待确认'), 'archived view renders 待确认 badge on c1');

    // Deleting c1 clears persisted guard & unconfirmedArchiveIds immediately!
    coldApi.clearDeletedConversationArchive('c1');
    await flushMicrotasks();
    coldApi = hCold.render(mCold.exports.useConversationArchives, u1Props);
    assert.equal(coldApi.unconfirmedArchiveIds.size, 0, 'delete cleared unconfirmedArchiveIds');
    assert.equal(coldApi.archivedIds.has('c1'), false, 'delete cleared hidden guard');
    assert.equal(lsMap.has(u1PersistKey), false, 'delete removed persisted storage entry');

    hList.unmount();
    hCold.unmount();
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
    globalThis.confirm = origConfirm;
  }
});

test('R7 Real Web Hook + UI: mid-confirm-GET unmount rebuild restores hidden guard & 待确认 badge, storage quota failure blocks PUT & surfaces explicit banner, and multi-tab A/B + delete tombstone fencing', async () => {
  const hookBuilt = await esbuild.build({
    entryPoints: [path.resolve(process.cwd(), 'src/hooks/useConversationArchives.js')],
    bundle: true,
    write: false,
    format: 'cjs',
    external: ['react'],
  });

  const lsMap = new Map();
  let failSetItem = false;
  const storageListeners = new Set();
  const mockLocalStorage = {
    get length() { return lsMap.size; },
    key(i) { return [...lsMap.keys()][i] ?? null; },
    getItem(k) { return lsMap.has(k) ? lsMap.get(k) : null; },
    setItem(k, v) {
      if (failSetItem) throw new Error('QuotaExceededError');
      const key = String(k);
      const val = String(v);
      const oldValue = lsMap.has(key) ? lsMap.get(key) : null;
      lsMap.set(key, val);
      for (const fn of [...storageListeners]) fn({ key, oldValue, newValue: val });
    },
    removeItem(k) {
      const key = String(k);
      const oldValue = lsMap.has(key) ? lsMap.get(key) : null;
      lsMap.delete(key);
      for (const fn of [...storageListeners]) fn({ key, oldValue, newValue: null });
    },
  };

  const origWindow = globalThis.window;
  const origDoc = globalThis.document;
  const origFetch = globalThis.fetch;

  globalThis.window = {
    location: { origin: 'https://flops.example.test' },
    localStorage: mockLocalStorage,
    addEventListener(type, fn) { if (type === 'storage') storageListeners.add(fn); },
    removeEventListener(type, fn) { if (type === 'storage') storageListeners.delete(fn); },
  };
  globalThis.document = { visibilityState: 'visible', addEventListener() {}, removeEventListener() {} };

  let mode = 'e1';
  let holdConfirmGet = false;
  let releaseConfirmGet = null;
  let putCalls = 0;

  globalThis.fetch = async (url, init = {}) => {
    const u = String(url);
    const method = (init.method || 'GET').toUpperCase();
    if (u.endsWith('/api/user/conversation-archives') && method === 'GET') {
      if (holdConfirmGet) {
        holdConfirmGet = false;
        await new Promise((resolve) => { releaseConfirmGet = resolve; });
      }
      if (mode === 'e1') return { ok: true, status: 200, json: async () => ({ conversation_ids: ['c1', 'c2'], epoch: 'e1', seq: 5 }) };
      if (mode === 'e2-ok') return { ok: true, status: 200, json: async () => ({ conversation_ids: ['c2'], epoch: 'e2', seq: 2 }) };
      return { ok: true, status: 200, json: async () => ({ conversation_ids: [], epoch: 'e3', seq: 0 }) };
    }
    if (u.includes('/api/user/conversation-archives/') && method === 'PUT') {
      putCalls += 1;
      mode = 'e3';
      return { ok: true, status: 200, json: async () => ({ conversation_ids: ['c2'], epoch: 'e2', seq: 2 }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  try {
    const mountHook = () => {
      const h = createHookHarness();
      const m = { exports: {} };
      new Function('require', 'module', 'exports', hookBuilt.outputFiles[0].text)(
        (spec) => (spec === 'react' ? h.ReactMock : {}),
        m,
        m.exports,
      );
      return { h, useConversationArchives: m.exports.useConversationArchives };
    };

    const u1Props = {
      authenticated: true,
      userId: 'u1',
      getAuthHeaders: () => ({ Authorization: 'Bearer u1' }),
      ownedConversationIds: new Set(['c1', 'c2']),
    };

    // 1. Storage quota failure BEFORE PUT -> remote PUT NEVER fires, explicit error banner shown!
    const tQuota = mountHook();
    let apiQ = tQuota.h.render(tQuota.useConversationArchives, u1Props);
    await flushMicrotasks();
    apiQ = tQuota.h.render(tQuota.useConversationArchives, u1Props);
    assert.ok(apiQ.archivedIds.has('c1'));

    failSetItem = true;
    await assert.rejects(() => apiQ.setConversationArchived('c1', false), (e) => e.persistenceFailed === true);
    assert.equal(putCalls, 0, 'remote PUT MUST NOT fire when localStorage write fails');
    apiQ = tQuota.h.render(tQuota.useConversationArchives, u1Props);
    assert.ok(apiQ.archivedIds.has('c1'), 'c1 remains hidden');
    assert.ok(apiQ.archiveError.includes('本地存储'), 'archiveError surfaces explicit persistence failure copy');
    failSetItem = false;
    tQuota.h.unmount();

    // 2. Unmount AFTER PUT returned e2/2 WHILE confirm GET is held -> rebuild restores c1 hidden on frame 0!
    mode = 'e1';
    const tMid = mountHook();
    let apiMid = tMid.h.render(tMid.useConversationArchives, u1Props);
    await flushMicrotasks();
    apiMid = tMid.h.render(tMid.useConversationArchives, u1Props);
    holdConfirmGet = true;
    const midP = apiMid.setConversationArchived('c1', false);
    await new Promise((r) => setTimeout(r, 15));
    assert.ok(releaseConfirmGet, 'confirm GET is held in flight');
    // Unmount (simulates tab reload / crash mid-confirm-GET)!
    tMid.h.unmount();
    await assert.rejects(() => midP, (e) => e.disposed === true);

    // Cold rebuild on same account against foreign e3/0 [] -> frame 0 AND post-GET keep c1 hidden & unconfirmed!
    mode = 'e3';
    const tRebuild = mountHook();
    let apiRe = tRebuild.h.render(tRebuild.useConversationArchives, u1Props);
    assert.ok(apiRe.archivedIds.has('c1'), 'rebuild frame-0 preserves c1 hidden after mid-confirm-GET unmount');
    assert.ok(apiRe.unconfirmedArchiveIds.has('c1'), 'rebuild frame-0 marks c1 unconfirmed');
    await flushMicrotasks();
    apiRe = tRebuild.h.render(tRebuild.useConversationArchives, u1Props);
    assert.ok(apiRe.archivedIds.has('c1'));
    assert.ok(apiRe.unconfirmedArchiveIds.has('c1'));

    // 3. Different serverOrigin for same userId u1 -> ZERO leak!
    const apiOtherOrigin = tRebuild.h.render(tRebuild.useConversationArchives, {
      ...u1Props,
      serverOrigin: 'https://other-server.test',
    });
    assert.equal(apiOtherOrigin.archivedIds.size, 0, 'different server endpoint sees ZERO guards');
    assert.equal(apiOtherOrigin.unconfirmedArchiveIds.size, 0);

    // Switch back to original origin & delete via second instance -> tombstone cleans c1 cleanly!
    apiRe = tRebuild.h.render(tRebuild.useConversationArchives, u1Props);
    const tTab2 = mountHook();
    const apiTab2 = tTab2.h.render(tTab2.useConversationArchives, u1Props);
    apiTab2.clearDeletedConversationArchive('c1');
    await flushMicrotasks();
    apiRe = tRebuild.h.render(tRebuild.useConversationArchives, u1Props);
    assert.equal(apiRe.unconfirmedArchiveIds.has('c1'), false, 'cross-tab delete tombstone cleared c1 in tab 1');

    tTab2.h.unmount();
    tRebuild.h.unmount();
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
  }
});

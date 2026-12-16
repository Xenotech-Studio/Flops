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

test('Option A Non-optimistic Nav Guard: Real ConversationList blocks navigation on 503/timeout unknown outcome, does NOT auto-retry, renders 结果未知/查询状态/忽略 with NO retry or inline archive while unknown, and navigates ONLY after dismiss + authoritative PUT 200', async () => {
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
  let putCalls = 0;
  let putMode = '503';
  let latestSyncState = { archiveIds: [], archivedIds: new Set(), unconfirmedIds: new Set(), supported: false };

  const sync = createConversationArchiveSync({
    request: async (change) => {
      if (!change) return { conversation_ids: [], epoch: 'e1', seq: 5, cas_supported: true, cas_gate_mode: 'enforced', item_revs: {} };
      putCalls += 1;
      if (putMode === '503') throw createArchiveHttpError(503, 'Service Unavailable');
      if (putMode === 'bad-receipt') {
        return {
          conversation_ids: [],
          epoch: 'e1',
          seq: 5,
          cas_supported: true,
          cas_gate_mode: 'enforced',
          item_revs: {},
          op_status: { op_id: 'wrong-op-id', status: 'applied', conversation_id: 'c1', archived: true, epoch: 'e1', seq: 5 },
        };
      }
      return {
        conversation_ids: ['c1'],
        epoch: 'e1',
        seq: 6,
        cas_supported: true,
        cas_gate_mode: 'enforced',
        item_revs: { c1: 1 },
        op_status: { op_id: change.op_id, status: 'applied', conversation_id: 'c1', archived: true, epoch: 'e1', seq: 6, replayed: false },
      };
    },
    onChange: (st) => { latestSyncState = st; },
    onError: () => {},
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
    const renderList = () =>
      harness.render(ConversationList, {
        activeConversationId: 'c1',
        archivedIds: latestSyncState.archivedIds,
        unconfirmedArchiveIds: latestSyncState.unconfirmedIds,
        archiveSupported: true,
        canArchive: true,
        onSetConversationArchived: (id, archived) => sync.setArchived(id, archived),
        onCheckUnknownArchiveOp: (id) => sync.checkUnknownOp(id),
        onDismissUnknownArchiveOp: (id) => sync.dismissUnknownOp(id),
      });

    let tree = renderList();
    const archiveBtns = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '归档');
    archiveBtns[0].props.onClick({ stopPropagation() {} });
    await flushMicrotasks();

    assert.equal(putCalls, 1, 'ZERO automatic retry after 503');
    assert.deepEqual(navigatedTo, [], 'MUST NOT navigate when PUT fails 503');
    assert.equal(latestSyncState.archivedIds.has('c1'), false, 'non-optimistic: c1 stays in active list');
    assert.ok(latestSyncState.unconfirmedIds.has('c1'));

    tree = renderList();
    const badge = collectElements(tree, (el) => el.props?.['data-archive-unconfirmed-badge'] === 'true')[0];
    assert.ok(badge && textOf(badge).includes('结果未知'));
    assert.ok(collectElements(badge, (el) => el.type === 'button' && el.props['aria-label'] === '查询归档操作状态')[0]);
    assert.equal(
      collectElements(badge, (el) => el.type === 'button' && el.props['aria-label'] === '重试归档操作').length,
      0,
      'unsafe same-ID retry button MUST be removed',
    );
    const dismissBtn = collectElements(badge, (el) => el.type === 'button' && el.props['aria-label'] === '忽略未知状态提示')[0];
    assert.ok(dismissBtn);
    assert.ok(
      String(dismissBtn.props.title || '').includes('不会取消') && String(dismissBtn.props.title || '').includes('仍可能'),
      '忽略 button title MUST warn that earlier request is NOT cancelled and may still execute',
    );
    // Inline 归档 button on c1 is disabled/hidden while c1 is unknown (only c2 has one)
    const archiveBtnsWhileUnknown = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '归档');
    assert.equal(archiveBtnsWhileUnknown.length, 1, 'c1 inline 归档 button hidden while unknown');

    // User clicks 忽略 -> unlocks c1 -> PUT 200 with mismatched op_id MUST STILL block navigation & mark unknown!
    dismissBtn.props.onClick({ stopPropagation() {} });
    await flushMicrotasks();
    assert.equal(latestSyncState.unconfirmedIds.size, 0);
    tree = renderList();
    putMode = 'bad-receipt';
    const archiveBtnsBad = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '归档');
    archiveBtnsBad[0].props.onClick({ stopPropagation() {} });
    await flushMicrotasks();
    assert.deepEqual(navigatedTo, [], 'PUT 200 with mismatched op_id MUST NOT navigate');
    assert.ok(latestSyncState.unconfirmedIds.has('c1'), 'mismatched PUT 200 receipt marks c1 unknown');

    // Dismiss again, then explicit click with verified 3-field receipt -> navigates cleanly!
    sync.dismissUnknownOp('c1');
    tree = renderList();
    putMode = 'ok';
    const archiveBtns2 = collectElements(tree, (el) => el.type === 'button' && el.props['aria-label'] === '归档');
    assert.equal(archiveBtns2.length, 2, 'c1 inline 归档 restored after dismiss');
    archiveBtns2[0].props.onClick({ stopPropagation() {} });
    await flushMicrotasks();
    assert.deepEqual(navigatedTo, ['/c/c2']);
    assert.ok(latestSyncState.archivedIds.has('c1'));
    assert.equal(latestSyncState.unconfirmedIds.size, 0);

    sync.dispose();
    harness.unmount();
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

  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
  }
});

test('Option A Real Web Hook + UI: timeout marks 结果未知 with ZERO retry API & ZERO localStorage guards, blocks writes while unknown, verifies 3-field receipt strictly, adopts 409 item_rev conflict snapshot, and dismiss unlocks cleanly', async () => {
  const hookBuilt = await esbuild.build({
    entryPoints: [path.resolve(process.cwd(), 'src/hooks/useConversationArchives.js')],
    bundle: true,
    write: false,
    format: 'cjs',
    external: ['react'],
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

  globalThis.window = {
    location: { origin: 'https://flops.example.test' },
    localStorage: mockLocalStorage,
    addEventListener() {},
    removeEventListener() {},
  };
  globalThis.document = { visibilityState: 'visible', addEventListener() {}, removeEventListener() {} };

  let serverIds = ['c1'];
  let serverSeq = 5;
  const itemRevs = { c1: 1 };
  const appliedOps = new Map();
  let nextPutMode = 'timeout';
  const putRequests = [];
  const getOpIdQueries = [];

  globalThis.fetch = async (url, init = {}) => {
    const u = String(url);
    const method = (init.method || 'GET').toUpperCase();
    if (u.includes('/api/user/conversation-archives') && method === 'GET') {
      const parsed = new URL(u, 'https://flops.example.test');
      const qOpId = parsed.searchParams.get('op_id');
      const includeRevs = parsed.searchParams.get('include_item_revs') === '1';
      if (qOpId) getOpIdQueries.push(qOpId);
      const snap = { conversation_ids: [...serverIds], epoch: 'e1', seq: serverSeq };
      if (includeRevs || qOpId) {
        snap.cas_supported = true;
        snap.cas_gate_mode = 'enforced';
        snap.item_revs = { ...itemRevs };
      }
      if (qOpId) {
        const rec = appliedOps.get(qOpId);
        snap.op_status = rec
          ? { op_id: qOpId, status: 'applied', ...rec, retention_seconds: 86400, retention_max_ops: 200 }
          : { op_id: qOpId, status: 'not_found', retention_seconds: 86400, retention_max_ops: 200 };
      }
      return { ok: true, status: 200, json: async () => snap };
    }
    if (u.includes('/api/user/conversation-archives/') && method === 'PUT') {
      const id = decodeURIComponent(u.split('/').pop());
      const body = JSON.parse(init.body || '{}');
      putRequests.push({ id, archived: body.archived, op_id: body.op_id, expected_item_rev: body.expected_item_rev });
      if (nextPutMode === 'timeout') {
        const err = new Error('Timeout');
        err.name = 'TimeoutError';
        throw err;
      }
      if (body.op_id && appliedOps.has(body.op_id)) {
        const rec = appliedOps.get(body.op_id);
        return {
          ok: true,
          status: 200,
          json: async () => ({
            conversation_ids: [...serverIds],
            epoch: 'e1',
            seq: serverSeq,
            item_revs: { ...itemRevs },
            op_status: { op_id: body.op_id, status: 'applied', ...rec, replayed: true },
          }),
        };
      }
      const curRev = itemRevs[id] || 0;
      if (body.expected_item_rev !== undefined && body.expected_item_rev !== curRev) {
        return {
          ok: false,
          status: 409,
          json: async () => ({
            detail: {
              code: 'archive_item_rev_conflict',
              conversation_id: id,
              expected_item_rev: body.expected_item_rev,
              current_item_rev: curRev,
              snapshot: {
                conversation_ids: [...serverIds],
                epoch: 'e1',
                seq: serverSeq,
                cas_supported: true,
                cas_gate_mode: 'enforced',
                item_revs: { ...itemRevs },
              },
            },
          }),
        };
      }
      if (body.archived) {
        if (!serverIds.includes(id)) { serverIds = [id, ...serverIds]; serverSeq += 1; }
      } else if (serverIds.includes(id)) {
        serverIds = serverIds.filter((x) => x !== id); serverSeq += 1;
      }
      itemRevs[id] = curRev + 1;
      const rec = { conversation_id: id, archived: Boolean(body.archived), epoch: 'e1', seq: serverSeq, item_rev: itemRevs[id] };
      if (body.op_id) appliedOps.set(body.op_id, rec);
      return {
        ok: true,
        status: 200,
        json: async () => ({
          conversation_ids: [...serverIds],
          epoch: 'e1',
          seq: serverSeq,
          cas_supported: true,
          cas_gate_mode: 'enforced',
          item_revs: { ...itemRevs },
          op_status: { op_id: body.op_id, status: 'applied', ...rec, replayed: false },
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  try {
    const h = createHookHarness();
    const m = { exports: {} };
    new Function('require', 'module', 'exports', hookBuilt.outputFiles[0].text)(
      (spec) => (spec === 'react' ? h.ReactMock : {}),
      m,
      m.exports,
    );
    const { useConversationArchives } = m.exports;
    const u1Props = {
      authenticated: true,
      userId: 'u1',
      getAuthHeaders: () => ({ Authorization: 'Bearer u1' }),
      ownedConversationIds: new Set(['c1', 'c2']),
    };

    let api = h.render(useConversationArchives, u1Props);
    await flushMicrotasks();
    api = h.render(useConversationArchives, u1Props);
    assert.ok(api.archivedIds.has('c1'));
    assert.equal(typeof api.retryUnknownArchiveOp, 'undefined', 'unsafe retry API MUST NOT exist on Web hook');

    // 1. Unarchive times out -> stays hidden, marks unconfirmedArchiveIds, ZERO auto-retry, ZERO localStorage guard keys!
    let tErr = null;
    await api.setConversationArchived('c1', false).catch((e) => { tErr = e; });
    assert.ok(tErr && tErr.resultUnknown === true && tErr.opId);
    const op1 = tErr.opId;
    assert.equal(putRequests[0].expected_item_rev, 1, 'PUT sends expected_item_rev from GET include_item_revs=1');
    api = h.render(useConversationArchives, u1Props);
    assert.ok(api.archivedIds.has('c1'), 'c1 stays hidden on timeout');
    assert.ok(api.unconfirmedArchiveIds.has('c1'));
    assert.ok(api.archiveError.includes('查询状态'));
    assert.equal(putRequests.length, 1, 'ZERO automatic retry PUT');
    for (const k of lsMap.keys()) {
      assert.equal(k.startsWith('flops_archive_guard'), false, 'Option A writes ZERO guard keys');
      assert.equal(k.startsWith('flops_archive_tombstone'), false, 'Option A writes ZERO tombstone keys');
    }

    // 2. Writes while unknown are BLOCKED with retryBlocked=true (zero extra PUTs!)
    await assert.rejects(() => api.setConversationArchived('c1', false), (e) => e.retryBlocked === true);
    assert.equal(putRequests.length, 1, 'blocked write sends ZERO PUTs');

    // 3. Read-only 查询状态 while delayed PUT still executing -> not_found -> stays honestly unknown!
    const chk = await api.checkUnknownArchiveOp('c1');
    assert.equal(chk.status, 'not_found');
    assert.equal(getOpIdQueries[getOpIdQueries.length - 1], op1);
    api = h.render(useConversationArchives, u1Props);
    assert.ok(api.unconfirmedArchiveIds.has('c1'));
    assert.equal(putRequests.length, 1);

    // 4. Receipt with mismatched archived direction is REJECTED (stays unknown)!
    appliedOps.set(op1, { conversation_id: 'c1', archived: true, epoch: 'e1', seq: 6, item_rev: 2 });
    const chkBad = await api.checkUnknownArchiveOp('c1');
    assert.equal(chkBad.status, 'mismatch');
    api = h.render(useConversationArchives, u1Props);
    assert.ok(api.unconfirmedArchiveIds.has('c1'), 'mismatched receipt MUST NOT clear unknown');

    // 5. Verified 3-field receipt clears unknown cleanly (while preserving Device 2 re-archive)!
    appliedOps.set(op1, { conversation_id: 'c1', archived: false, epoch: 'e1', seq: 6, item_rev: 2 });
    serverIds = ['c1'];
    serverSeq = 7;
    itemRevs.c1 = 3;
    const chkOk = await api.checkUnknownArchiveOp('c1');
    assert.equal(chkOk.status, 'applied');
    api = h.render(useConversationArchives, u1Props);
    assert.ok(api.archivedIds.has('c1'), 'Device 2 archive preserved');
    assert.equal(api.unconfirmedArchiveIds.size, 0);

    // 6. Server-side 409 item_rev conflict adopts authoritative snapshot without marking unknown!
    itemRevs.c1 = 4;
    serverIds = [];
    serverSeq = 8;
    nextPutMode = 'ok';
    await assert.rejects(() => api.setConversationArchived('c1', false), (e) => e.authoritativeConflict === true);
    api = h.render(useConversationArchives, u1Props);
    assert.equal(api.archivedIds.has('c1'), false, '409 snapshot adopted into hook state');
    assert.equal(api.unconfirmedArchiveIds.size, 0);

    // 7. Manual dismiss escape hatch unlocks AND surfaces honest non-cancellation warning!
    nextPutMode = 'timeout';
    await assert.rejects(() => api.setConversationArchived('c1', true), (e) => e.resultUnknown === true);
    api = h.render(useConversationArchives, u1Props);
    assert.ok(api.unconfirmedArchiveIds.has('c1'));
    api.dismissUnknownArchiveOp('c1');
    api = h.render(useConversationArchives, u1Props);
    assert.equal(api.unconfirmedArchiveIds.size, 0);
    assert.ok(
      api.archiveError.includes('不会取消') && api.archiveError.includes('仍可能'),
      'dismissUnknownArchiveOp MUST display honest warning that old op may still execute',
    );

    h.unmount();
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
  }
});

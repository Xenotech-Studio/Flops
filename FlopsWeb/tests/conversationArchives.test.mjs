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

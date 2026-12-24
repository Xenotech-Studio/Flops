import { useDeletedTreeTabs } from "./useDeletedTreeTabs.js";
import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Link2, ListTree, Quote, X } from 'lucide-react';
import * as Y from 'yjs';
import SidebarModeSwitcher from './SidebarModeSwitcher.jsx';
import { SIDEBAR_MODES } from './sidebarModes.js';
import RichEditor from '../flowdoc-editor-core/Editor.jsx';
import EditorSkeleton from '../flowdoc-editor-core/Editor/components/EditorSkeleton.jsx';
import FloatingOutline from '../flowdoc-editor-core/Editor/components/FloatingOutline.jsx';
import {
  acquireDocSession,
  makeDocSessionKey,
  retainDocSession,
} from '../flowdoc/cowriterDocSession.js';
import TranscriptionEditor from '../flowdoc-editor-core/TranscriptionEditor.jsx';
import PaperEditor from '../flowdoc-editor-core/PaperEditor.jsx';
import WebPageEditor from '../flowdoc-editor-core/WebPageEditor.jsx';
import DocumentBlockEditor from '../flowdoc-editor-core/DocumentBlockEditor.jsx';
import { FastapiWSProvider } from '../flowdoc-editor-core/SyncProvider.js';
import { DocTreeManager } from '../tree/DocTreeManager.js';
import { useFlowDocItemTitle, TAB_DRAG_MIMES, tabDragSession } from '../flops-chat-ui';
import { FlowBaseView, setFlowBaseAuthProvider } from '../flowdoc-editor-core/flowbase';
import CowriterFlowDocTreeSidebar from './CowriterFlowDocTreeSidebar.jsx';
import FlowDocToast from './FlowDocToast.jsx';
import { normalizeCowriterChromeTextPreset } from '../utils/cowriterEditorChromePreset.js';
import { isCowriterCreateDraftDocId } from '../utils/cowriterCreateDocDraft.js';
import { normalizeSubdocRefs } from '../utils/subdocsMeta.js';
import {
  readCowriterDocItemSnapshot,
  writeCowriterDocItemSnapshot,
} from '../flowdoc/cowriterDocItemSnapshot.js';

const FLOWDOC_ORIGIN =
  typeof import.meta !== 'undefined' && import.meta.env?.VITE_FLOWDOC_WEB_ORIGIN
    ? String(import.meta.env.VITE_FLOWDOC_WEB_ORIGIN).replace(/\/$/, '')
    : 'https://doc.xenotech.studio';

/**
 * 从内容元素向上找最近的滚动容器（computed overflow-y 为 auto/scroll）。
 *
 * 内嵌文档的滚动容器是 core PaperEditor 内部的 .paper-subdoc-embed，宿主拿不到它的 ref，
 * 故在挂载时上溯认领。该容器本就是 overflow-y:auto，不再另套滚动层（会变成双层滚动）。
 * 判定用 computed style 而非 scrollHeight——后者在内容未超长时为假。
 */
function findScrollParent(el) {
  let n = el && el.parentElement;
  while (n) {
    const oy = getComputedStyle(n).overflowY;
    if (oy === 'auto' || oy === 'scroll') return n;
    n = n.parentElement;
  }
  return null;
}

const PROMOTE_SUBDOC_CONFIRM_MSG =
  '将把此内嵌文档移入侧栏文档树，与当前宿主文档同级，并紧挨在宿主之后。该操作目前不可恢复（无法自动变回内嵌关系）。确定继续吗？';

/** Web：无远端 base 时用站内相对路径；与 Desktop 传入 session.server_base_url 时行为一致 */
function flowdocTxBase(serverBaseUrl) {
  const s = String(serverBaseUrl || '').trim().replace(/\/$/, '');
  if (s) return `${s}/api/flowdoc/tx`;
  return '/api/flowdoc/tx';
}

function flowdocWsServerUrl(serverBaseUrl) {
  const root = String(serverBaseUrl || '').trim().replace(/\/$/, '');
  if (root) {
    try {
      const u = new URL(root);
      const wsProto = u.protocol === 'https:' ? 'wss:' : 'ws:';
      return `${wsProto}//${u.host}/api/flowdoc`;
    } catch {
      return '';
    }
  }
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${protocol}//${window.location.host}/api/flowdoc`;
}

function flowdocHttpApiRoot(serverBaseUrl) {
  const s = String(serverBaseUrl || '').trim().replace(/\/$/, '');
  if (s) return `${s}/api/flowdoc`;
  return '/api/flowdoc';
}

const TEXT_PRESET_MENU_EST_W = 240;
const TEXT_PRESET_MENU_EST_H = 148;

function clampCowriterTextPresetMenuPos(clientX, clientY) {
  const pad = 8;
  const w = typeof window !== 'undefined' ? window.innerWidth : 800;
  const h = typeof window !== 'undefined' ? window.innerHeight : 600;
  const x = Math.min(Math.max(pad, clientX), w - TEXT_PRESET_MENU_EST_W - pad);
  const y = Math.min(Math.max(pad, clientY), h - TEXT_PRESET_MENU_EST_H - pad);
  return { x, y };
}

/** Mac：Command+点击；Windows/Linux：Ctrl+点击。Shift+点击亦保留目录（避免 Mac 上 Ctrl+左键触发系统菜单） */
function flowDocTreeClickKeepsSidebarOpen(e) {
  if (!e) return false;
  if (e.shiftKey) return true;
  const mac =
    typeof navigator !== 'undefined' &&
    (/(?:Mac|iPhone|iPad|iPod)/i.test(navigator.platform || '') || /Mac OS/i.test(navigator.userAgent || ''));
  return mac ? e.metaKey : e.ctrlKey;
}

/** 与 FlowTask ProjectViewToggle 一致：灰色轨道 + 选中项白色浮片；多文档时可关单页 */
function CowriterDocTabSegment({ docId, conversationId, isActive, onSelect, onCloseTab, allowClose, labelOverride, onContextMenu }) {
  const resolvedName = useFlowDocItemTitle(docId, conversationId);
  const label = useMemo(() => {
    const o = typeof labelOverride === 'string' ? labelOverride.trim() : '';
    if (o) return o;
    const trimmed = resolvedName && String(resolvedName).trim() ? String(resolvedName).trim() : '';
    return trimmed || docId || '—';
  }, [labelOverride, resolvedName, docId]);

  const handleContextMenu = useCallback(
    (e) => {
      if (typeof onContextMenu !== 'function') return;
      e.preventDefault();
      e.stopPropagation();
      const rect = e.currentTarget.getBoundingClientRect();
      onContextMenu(docId, { rect, label });
    },
    [onContextMenu, docId, label],
  );

  const canRef = !isCowriterCreateDraftDocId(docId);
  const dragSessionIdRef = useRef(null);
  useEffect(() => () => {
    if (dragSessionIdRef.current != null) {
      tabDragSession.endSession(dragSessionIdRef.current);
      dragSessionIdRef.current = null;
    }
  }, []);

  return (
    <div
      className={`cowriter-doc-tab-segment${isActive ? ' cowriter-doc-tab-segment--active' : ''}`}
      role="none"
      data-cowriter-doc-tab={docId}
      draggable={canRef}
      onDragStart={
        canRef
          ? (e) => {
              e.dataTransfer.setData(TAB_DRAG_MIMES.FLOWDOC, docId);
              e.dataTransfer.effectAllowed = 'copyMove';
              const sid = tabDragSession.startSession({
                sourceKind: 'flowdoc',
                mime: TAB_DRAG_MIMES.FLOWDOC,
                dragItemId: docId,
                refDescriptor: { kind: 'flowdoc_full', docId, title: label },
                onEnd: () => {
                  if (dragSessionIdRef.current === sid) dragSessionIdRef.current = null;
                },
              });
              dragSessionIdRef.current = sid;
            }
          : undefined
      }
      onDragEnd={
        canRef
          ? () => {
              if (dragSessionIdRef.current != null) {
                tabDragSession.endSession(dragSessionIdRef.current);
              }
            }
          : undefined
      }
      onContextMenu={handleContextMenu}
    >
      <button
        type="button"
        className="cowriter-doc-tab-segment-main"
        role="tab"
        aria-selected={isActive}
        id={`cowriter-tab-${docId}`}
        onClick={() => onSelect(docId)}
        title={label}
      >
        <span className="cowriter-doc-tab-segment-label">{label}</span>
      </button>
      {allowClose ? (
        <button
          type="button"
          className="cowriter-doc-tab-segment-dismiss"
          aria-label={`关闭文档 ${label}`}
          title="关闭此文档"
          onClick={(e) => {
            e.stopPropagation();
            onCloseTab(docId);
          }}
        >
          <X className="cowriter-doc-tab-segment-dismiss-icon" size={10} strokeWidth={2} aria-hidden />
        </button>
      ) : null}
    </div>
  );
}

function CowriterLocalDraftSession({ docId, hidden, localDraftMarkdown, chromeTextPreset = 'default' }) {
  const id = typeof docId === 'string' ? docId.trim() : '';
  const draftMd = typeof localDraftMarkdown === 'string' ? localDraftMarkdown : '';
  const preset =
    chromeTextPreset === 'small' || chromeTextPreset === 'compact' || chromeTextPreset === 'default'
      ? chromeTextPreset
      : 'default';
  const editorWrapperClass =
    preset === 'default' ? 'editor-wrapper' : `editor-wrapper flowdoc-editor-text-preset-${preset}`;
  return (
    <div className="cowriter-doc-session-layer" role="tabpanel" aria-labelledby={`cowriter-tab-${id}`} hidden={hidden}>
      <div className="cowriter-doc-pane-body cowriter-doc-pane-body--rich cowriter-doc-session-body">
        <div className="cowriter-rich-editor-wrap" data-cowriter-chrome-text-preset={preset}>
          <div className={editorWrapperClass}>
            <DocumentBlockEditor content={draftMd} docId={id} editable={false} />
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * 单个文档：富文本为 Yjs + WS + RichEditor；Paper 为 PaperEditor（无 Yjs）。隐藏时富文本仍挂载以保持协同连接。
 */
/**
 * 不走 Yjs 的 docKind：落到这些类型时会话池会断掉投机建立的连接。
 * 'loading' 刻意**不在**列表里 —— 类型未知时先连，与 getItem 并行，省一个串行往返。
 */
const NON_YJS_DOC_KINDS = ['paper', 'webpage', 'flowbase', 'unsupported', 'error'];

/** 骨架屏兜底超时（ms）：core 的 onReady 万一没接上，宿主也不能被永久卡在骨架态（core 侧兜底 3s） */
const SKELETON_FALLBACK_MS = 5000;
/** 淡出过渡时长兜底卸载（须 > Chat.css 里的 transition 时长） */
const SKELETON_FADE_MS = 260;

/**
 * 编辑器骨架屏状态机：编辑器**始终挂载**，骨架绝对定位盖在它上面，
 * onReady（或兜底超时）后淡出，过渡结束再卸载 —— 全程不换 DOM，所以不会跳位。
 *
 * 不做 docId 变化时的复位：session 组件在池里按 key={docId} 挂载，一个实例只服务一个文档；
 * 而且复位 effect 会晚于子组件的 onReady effect 执行，反而会把已就绪的状态又推回未就绪。
 */
function useEditorSkeleton() {
  const [ready, setReady] = useState(false);
  const [mounted, setMounted] = useState(true);

  useEffect(() => {
    if (ready) return undefined;
    const t = window.setTimeout(() => setReady(true), SKELETON_FALLBACK_MS);
    return () => window.clearTimeout(t);
  }, [ready]);

  useEffect(() => {
    if (!ready || !mounted) return undefined;
    // 用定时器而不是 transitionend：标签页隐藏（display:none）时过渡事件根本不会触发
    const t = window.setTimeout(() => setMounted(false), SKELETON_FADE_MS);
    return () => window.clearTimeout(t);
  }, [ready, mounted]);

  const onEditorReady = useCallback(() => setReady(true), []);
  return { ready, mounted, onEditorReady };
}

function CowriterConnectedDocSession({
  docId,
  conversationId,
  getAuthHeaders,
  token,
  authenticated,
  serverBaseUrl,
  hidden,
  focusAnchorRequest,
  onFocusAnchorHandled,
  /** 打开锚点后切换到该内嵌 subdoc（Paper 顶栏胶囊）；就绪后由 onConsumedPendingSubdocTab 清除 */
  pendingSubdocTabId = null,
  onConsumedPendingSubdocTab,
  /** 转为普通文档后在 Cowriter 中打开该文档（与侧栏 onOpenDoc 一致） */
  onCowriterOpenDoc = null,
  chromeTextPreset,
  paperViewModeTogglePlacement = 'bottom',
  paperHeaderSlotId = 'flowdoc-paper-header-slot',
  /** 登录用户系统的用户 id，与 WebSocket access_token 一致（不再使用临时 u_*） */
  collabUser = null,
  /** 选区→聊天引用：可选回调；提供时 RichEditor 选区悬浮工具栏新增"引用到聊天" */
  onPickSelectionAsChatRef = null,
}) {
  const id = typeof docId === 'string' ? docId.trim() : '';

  const treeBase = flowdocTxBase(serverBaseUrl);
  const treeManager = useMemo(
    () =>
      new DocTreeManager({
        getAuthHeaders,
        getConversationId: () => String(conversationId || '').trim(),
        baseUrl: treeBase,
      }),
    [getAuthHeaders, conversationId, treeBase],
  );

  /**
   * 上次见过的 item type / name / meta，按 docId 维度落 localStorage（cowriterDocItemSnapshot）。
   * key={docId} 时 useState 初始化只跑一次；同一文档重开走 seed，跳过"正在加载文档…"占位，
   * 背景 getItem 回来再对账 / 写回快照。
   */
  const seedSnapshot = useMemo(() => {
    if (!id) return null;
    const snap = readCowriterDocItemSnapshot(id);
    if (!snap) return null;
    if (snap.type === 'paper' || snap.type === 'document') return snap;
    return null;
  }, [id]);

  const [docKind, setDocKind] = useState(() => {
    if (!seedSnapshot) return 'loading';
    if (seedSnapshot.type === 'paper') return 'paper';
    if (seedSnapshot.type === 'flowbase') return 'flowbase';
    return 'rich';
  });
  const [paperPdfUrl, setPaperPdfUrl] = useState(() => {
    if (seedSnapshot?.type !== 'paper') return '';
    const m = seedSnapshot.meta || {};
    return typeof m.pdf_url === 'string' ? m.pdf_url : '';
  });
  const [paperMeta, setPaperMeta] = useState(() => {
    if (seedSnapshot?.type !== 'paper') return null;
    return seedSnapshot.meta && typeof seedSnapshot.meta === 'object' ? { ...seedSnapshot.meta } : {};
  });
  const [docLoadError, setDocLoadError] = useState('');
  /** flowbase 节点在树 meta 里指向的 base_id（原生渲染多维表格用） */
  const [flowbaseBaseId, setFlowbaseBaseId] = useState('');
  /** 树 API 已解析的富文本书名，传入 RichEditor 避免与 getItem(id) 重复请求 */
  const [richDocTreeTitle, setRichDocTreeTitle] = useState(() => {
    if (seedSnapshot?.type !== 'document') return null;
    const n = seedSnapshot.name;
    return n != null && String(n).trim() ? String(n).trim() : null;
  });
  /** Paper 主文档自身在树里的名字；用于内嵌 doc 选区引用时给出宿主标题 */
  const [paperHostTitle, setPaperHostTitle] = useState(() => {
    if (seedSnapshot?.type !== 'paper') return null;
    const n = seedSnapshot.name;
    return n != null && String(n).trim() ? String(n).trim() : null;
  });
  /** Paper 锚点 meta.subdocs（与 FlowDoc 一致；Cowriter 侧栏不列出 subdoc，但在 Paper 顶栏胶囊展示） */
  const [anchorSubdocs, setAnchorSubdocs] = useState(() => {
    if (seedSnapshot?.type !== 'paper') return [];
    return normalizeSubdocRefs(seedSnapshot.meta || {});
  });
  const [subdocActiveTab, setSubdocActiveTab] = useState('main');
  const [subdocNamesById, setSubdocNamesById] = useState({});
  const [nestedPaperPdfUrl, setNestedPaperPdfUrl] = useState('');
  const [nestedPaperMeta, setNestedPaperMeta] = useState(null);
  const [subdocWebPageUrl, setSubdocWebPageUrl] = useState('');
  const [subdocWebPageMode, setSubdocWebPageMode] = useState('iframe');
  const [subdocTabMenuOpenId, setSubdocTabMenuOpenId] = useState(null);
  const [subdocTabMenuPlacement, setSubdocTabMenuPlacement] = useState(null);
  const subdocTabMenuDropdownRef = useRef(null);
  /** 浮动标题大纲：滚动容器（.cowriter-rich-editor-wrap）+ 编辑内容（.editor-wrapper）的 ref，用于动态测 gutter */
  const richScrollWrapRef = useRef(null);
  const richContentRef = useRef(null);

  /*
   * 内嵌富文本文档（Paper 内嵌 NOTE/EXP）的浮动大纲接线。与主文档同构，但滚动容器
   * .paper-subdoc-embed 在 core 里、宿主没有它的 ref，故用 findScrollParent 在挂载时上溯认领：
   *   contentCb 拿到 .editor-wrapper → 存进 contentRef（喂 editorContentRef）→ 上溯出滚动容器。
   * scrollRef 必须随认领结果换新对象：FloatingOutline 的一众 effect 把 scrollContainerRef 放在
   * 依赖里读 .current，若沿用同一个 ref 对象，认领完成不会触发重跑，大纲会停在「没有滚动容器」态。
   */
  const paperSubdocContentRef = useRef(null);
  const [paperSubdocScrollEl, setPaperSubdocScrollEl] = useState(null);
  const paperSubdocContentCb = useCallback((el) => {
    paperSubdocContentRef.current = el;
    setPaperSubdocScrollEl(el ? findScrollParent(el) : null);
  }, []);
  const paperSubdocScrollRef = useMemo(
    () => ({ current: paperSubdocScrollEl }),
    [paperSubdocScrollEl],
  );

  const authReady = typeof getAuthHeaders === 'function';
  const tokenOk = typeof token === 'string' && token.trim().length > 0;
  // cookie-SSO：浏览器读不到 JS token（token 恒 null）但已登录（authenticated）。此时 WS/HTTP
  // 同源自动带 HttpOnly SSO Cookie，后端已加 cookie 回退鉴权，故 authed 放行；WS URL 不拼
  // access_token（FastapiWSProvider 见空即省略该参数），让 cookie 承载。Desktop 仍有真 token，tokenOk=true。
  const authed = tokenOk || Boolean(authenticated);
  const missingTokenMsg = id && authReady && !authed ? '未登录，无法建立文档协同连接' : '';

  const httpRoot = flowdocHttpApiRoot(serverBaseUrl);
  const wsServerUrl = flowdocWsServerUrl(serverBaseUrl);

  /** 富文本 / 听写正文的骨架屏（编辑器常驻挂载，骨架盖在上面淡出） */
  const editorSkeleton = useEditorSkeleton();

  /* provider 工厂在渲染期读这两个 ref：它们的身份变化不该重建 WS 连接
     （鉴权头每次调用现取，协同身份由下方 setUser effect 增量更新）。 */
  const getAuthHeadersRef = useRef(getAuthHeaders);
  getAuthHeadersRef.current = getAuthHeaders;
  const collabUserRef = useRef(collabUser);
  collabUserRef.current = collabUser;

  useEffect(() => {
    if (!id || !authReady || !authed) {
      setDocKind('loading');
      setPaperMeta(null);
      setPaperPdfUrl('');
      setDocLoadError('');
      setAnchorSubdocs([]);
      setRichDocTreeTitle(null);
      setPaperHostTitle(null);
      return undefined;
    }
    let cancelled = false;
    /*
     * 有 seedSnapshot 时不重置为 'loading'：让 seeded paper/rich 首帧保持，背景 getItem 回来再对账。
     * 没 seed 时按老路径走，避免首次打开闪烁。
     */
    const hasSeed = !!seedSnapshot;
    setDocLoadError('');
    (async () => {
      try {
        const item = await treeManager.getItem(id);
        if (cancelled) return;
        writeCowriterDocItemSnapshot(id, item);
        const t = item?.type;
        if (t === 'paper') {
          setRichDocTreeTitle(null);
          const nm = item?.name;
          const nextHost = nm != null && String(nm).trim() ? String(nm).trim() : null;
          setPaperHostTitle((prev) => (prev === nextHost ? prev : nextHost));
          const meta = item.meta && typeof item.meta === 'object' ? item.meta : {};
          const nextPdf = typeof meta.pdf_url === 'string' ? meta.pdf_url : '';
          setPaperPdfUrl((prev) => (prev === nextPdf ? prev : nextPdf));
          setPaperMeta({ ...meta });
          const nextSubs = normalizeSubdocRefs(meta);
          setAnchorSubdocs((prev) => {
            if (
              prev.length === nextSubs.length &&
              prev.every((p, i) => p.id === nextSubs[i].id && p.type === nextSubs[i].type)
            ) {
              return prev;
            }
            return nextSubs;
          });
          setDocKind((prev) => (prev === 'paper' ? prev : 'paper'));
        } else if (t === 'flowbase') {
          setRichDocTreeTitle(null);
          setPaperMeta(null);
          setPaperPdfUrl('');
          setAnchorSubdocs([]);
          setPaperHostTitle(null);
          const meta = item?.meta && typeof item.meta === 'object' ? item.meta : {};
          const baseId = typeof meta.base_id === 'string' ? meta.base_id : '';
          setFlowbaseBaseId((prev) => (prev === baseId ? prev : baseId));
          setDocKind((prev) => (prev === 'flowbase' ? prev : 'flowbase'));
        } else if (t === 'document') {
          const nm = item?.name;
          const nextTitle = nm != null && String(nm).trim() ? String(nm).trim() : null;
          setRichDocTreeTitle((prev) => (prev === nextTitle ? prev : nextTitle));
          setPaperMeta(null);
          setPaperPdfUrl('');
          setAnchorSubdocs((prev) => (prev.length === 0 ? prev : []));
          setPaperHostTitle(null);
          setDocKind((prev) => (prev === 'rich' ? prev : 'rich'));
        } else if (t === 'transcription') {
          // 顶层 transcription：与富文本同走 Yjs（snapshot + WS provider），但挂 TranscriptionEditor。
          setRichDocTreeTitle(null);
          setPaperMeta(null);
          setPaperPdfUrl('');
          setAnchorSubdocs((prev) => (prev.length === 0 ? prev : []));
          setPaperHostTitle(null);
          setDocKind((prev) => (prev === 'transcription' ? prev : 'transcription'));
        } else {
          setRichDocTreeTitle(null);
          setPaperMeta(null);
          setPaperPdfUrl('');
          setAnchorSubdocs([]);
          setPaperHostTitle(null);
          setDocKind('unsupported');
        }
      } catch (e) {
        if (cancelled) return;
        // 有 seed 时保留首帧（用户已能看 / 编辑），背景失败静默；无 seed 才走错误占位
        if (hasSeed) return;
        setRichDocTreeTitle(null);
        setDocLoadError(e?.message || '加载文档信息失败');
        setAnchorSubdocs([]);
        setDocKind('error');
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [id, treeManager, authReady, authed, seedSnapshot]);

  useEffect(() => {
    setSubdocActiveTab('main');
  }, [id]);

  useEffect(() => {
    setSubdocTabMenuOpenId(null);
  }, [id]);

  useEffect(() => {
    if (!anchorSubdocs.length) {
      setSubdocNamesById({});
      return undefined;
    }
    let cancelled = false;
    (async () => {
      const entries = await Promise.all(
        anchorSubdocs.map(async (e) => {
          try {
            const it = await treeManager.getItem(e.id);
            return it ? [e.id, it.name || '无标题'] : null;
          } catch {
            return null;
          }
        }),
      );
      if (cancelled) return;
      const next = {};
      for (const ent of entries) {
        if (ent) next[ent[0]] = ent[1];
      }
      setSubdocNamesById(next);
    })();
    return () => {
      cancelled = true;
    };
  }, [anchorSubdocs, treeManager]);

  useEffect(() => {
    if (subdocActiveTab === 'main') return;
    if (!anchorSubdocs.some((s) => s.id === subdocActiveTab)) {
      setSubdocActiveTab('main');
    }
  }, [subdocActiveTab, anchorSubdocs]);

  useEffect(() => {
    const onTitle = async (ev) => {
      const did = ev.detail?.docId;
      if (!did) return;
      if (!anchorSubdocs.some((s) => s.id === did)) return;
      try {
        const item = await treeManager.getItem(did);
        if (item?.name) setSubdocNamesById((prev) => ({ ...prev, [did]: item.name }));
      } catch {
        /* ignore */
      }
    };
    window.addEventListener('docTitleUpdated', onTitle);
    return () => window.removeEventListener('docTitleUpdated', onTitle);
  }, [anchorSubdocs, treeManager]);

  useEffect(() => {
    const onRefresh = async (ev) => {
      const aid = ev.detail?.anchorDocId != null ? String(ev.detail.anchorDocId).trim() : '';
      if (!aid || aid !== id || docKind !== 'paper') return;
      try {
        const item = await treeManager.getItem(id);
        if (item?.meta && typeof item.meta === 'object') {
          setAnchorSubdocs(normalizeSubdocRefs(item.meta));
        }
      } catch {
        /* ignore */
      }
    };
    window.addEventListener('flowdocAnchorSubdocsRefresh', onRefresh);
    return () => window.removeEventListener('flowdocAnchorSubdocsRefresh', onRefresh);
  }, [id, docKind, treeManager]);

  const handleRenameSubdoc = useCallback(
    async (subdocId) => {
      setSubdocTabMenuOpenId(null);
      if (!subdocId) return;
      const cur = subdocNamesById[subdocId]?.trim() || '无标题';
      const name = window.prompt('内嵌文档标题', cur);
      if (name == null) return;
      const t = name.trim();
      if (!t) return;
      try {
        await treeManager.updateDocTitle(subdocId, t);
        setSubdocNamesById((prev) => ({ ...prev, [subdocId]: t }));
        window.dispatchEvent(new CustomEvent('docTitleUpdated', { detail: { docId: subdocId } }));
      } catch (e) {
        console.error('Failed to rename subdoc:', e);
        window.dispatchEvent(
          new CustomEvent('flowdoc-toast', { detail: { message: '重命名失败', type: 'error' } }),
        );
      }
    },
    [subdocNamesById, treeManager],
  );

  const handleDeleteSubdoc = useCallback(
    async (subdocId) => {
      setSubdocTabMenuOpenId(null);
      if (!id || !subdocId) return;
      if (!window.confirm('确定删除该内嵌文档？内容将不可恢复。')) return;
      try {
        /*
         * 摘指针 + 删本体都在服务端一次完成：客户端不再读锚点、算数组、整份写回。
         * 那条老路是 subdoc 丢失的根因——本地基准只要旧一拍（别端、别标签页，或 agent
         * 在服务端直接建了 NOTE/EXP），期间新增的就会被整数组覆盖抹掉指针而永久脱链。
         * 顺带也不再经 normalizeSubdocRefs 往返，历史 string 形态 ref 不会被吞掉。
         */
        const { subdocs } = await treeManager.deleteSubdoc(subdocId, id);
        const subs = normalizeSubdocRefs({ subdocs });
        setAnchorSubdocs(subs);
        setSubdocActiveTab((active) => (active === subdocId ? 'main' : active));
        setSubdocNamesById((prev) => {
          const next = { ...prev };
          delete next[subdocId];
          return next;
        });
        window.dispatchEvent(
          new CustomEvent('flowdoc-toast', { detail: { message: '已删除内嵌文档', type: 'success' } }),
        );
        window.dispatchEvent(
          new CustomEvent('flowdocAnchorSubdocsRefresh', { detail: { anchorDocId: id } }),
        );
      } catch (e) {
        console.error('Failed to delete subdoc:', e);
        window.dispatchEvent(
          new CustomEvent('flowdoc-toast', { detail: { message: '删除失败', type: 'error' } }),
        );
      }
    },
    [id, treeManager],
  );

  const handleConfirmPromoteSubdoc = useCallback(
    async (promotedId, wasViewing) => {
      if (!promotedId || !id) return;
      try {
        await treeManager.promoteSubdocToTree(promotedId);
        // promote 改的是宿主的 meta.subdocs，客户端只作废了 subdoc 自己的缓存；不点名宿主会读到旧列表（胶囊残留）
        treeManager.invalidateItemCache(id);
        const parent = await treeManager.getItem(id);
        setAnchorSubdocs(normalizeSubdocRefs(parent.meta || {}));
        setSubdocNamesById((prev) => {
          const next = { ...prev };
          delete next[promotedId];
          return next;
        });
        setSubdocActiveTab('main');
        setSubdocTabMenuOpenId(null);
        window.dispatchEvent(new CustomEvent('flowdocDocTreeChanged'));
        if (wasViewing && typeof onCowriterOpenDoc === 'function') {
          onCowriterOpenDoc(promotedId);
        }
        window.dispatchEvent(
          new CustomEvent('flowdocRevealTreeItem', { detail: { itemId: promotedId } }),
        );
        window.dispatchEvent(
          new CustomEvent('flowdoc-toast', { detail: { message: '已转为普通文档', type: 'success' } }),
        );
      } catch (e) {
        console.error('Failed to promote subdoc:', e);
        window.dispatchEvent(
          new CustomEvent('flowdoc-toast', { detail: { message: '转换失败', type: 'error' } }),
        );
      }
    },
    [id, treeManager, onCowriterOpenDoc],
  );

  useLayoutEffect(() => {
    if (!subdocTabMenuOpenId) {
      setSubdocTabMenuPlacement(null);
      return;
    }
    const sync = () => {
      const el = document.querySelector(`[data-subdoc-tab-more="${subdocTabMenuOpenId}"]`);
      if (!el) return;
      const r = el.getBoundingClientRect();
      setSubdocTabMenuPlacement({
        top: r.bottom + 2,
        right: Math.max(8, window.innerWidth - r.right),
      });
    };
    sync();
    window.addEventListener('resize', sync);
    window.addEventListener('scroll', sync, true);
    return () => {
      window.removeEventListener('resize', sync);
      window.removeEventListener('scroll', sync, true);
    };
  }, [subdocTabMenuOpenId]);

  useEffect(() => {
    if (!subdocTabMenuOpenId) return;
    const close = () => setSubdocTabMenuOpenId(null);
    const onPointerDown = (e) => {
      if (e.target.closest(`[data-subdoc-tab-menu="${subdocTabMenuOpenId}"]`)) return;
      if (subdocTabMenuDropdownRef.current?.contains(e.target)) return;
      close();
    };
    const onKey = (e) => {
      if (e.key === 'Escape') close();
    };
    const isEmbeddedFocus = () => {
      const ae = document.activeElement;
      const tag = ae?.tagName;
      return tag === 'IFRAME' || tag === 'WEBVIEW';
    };
    const pollId = window.setInterval(() => {
      if (isEmbeddedFocus()) close();
    }, 120);
    const onWindowBlur = () => close();
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKey);
    window.addEventListener('blur', onWindowBlur);
    return () => {
      window.clearInterval(pollId);
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKey);
      window.removeEventListener('blur', onWindowBlur);
    };
  }, [subdocTabMenuOpenId]);

  useEffect(() => {
    const sid = typeof pendingSubdocTabId === 'string' ? pendingSubdocTabId.trim() : '';
    if (!sid || typeof onConsumedPendingSubdocTab !== 'function') return;
    if (docKind === 'loading') return;
    if (docKind !== 'paper') {
      onConsumedPendingSubdocTab();
      return;
    }
    // 新建 NOTE 等：meta.subdocs 可能尚未刷新；等 flowdocAnchorSubdocsRefresh 后再切换，勿提前 consume
    if (!anchorSubdocs.some((s) => s.id === sid)) {
      return;
    }
    setSubdocActiveTab(sid);
    onConsumedPendingSubdocTab();
  }, [pendingSubdocTabId, docKind, anchorSubdocs, onConsumedPendingSubdocTab]);

  /*
   * ydoc / provider 都从跨挂载的会话池里取（见 cowriterDocSession.js）：
   *  - 面板卸载再挂回来时正文还在，编辑器首帧就是内容，不再等一整个 snapshot 往返；
   *  - provider 渲染期同步可得（对齐 FlowDoc standalone 的 getDocProvider），
   *    不再走 effect + setTimeout(0) + setState 那一帧「正在连接协同编辑…」。
   *
   * 连接**不等 docKind**：只要 id / 鉴权 / wsServerUrl 齐了就先连（docKind==='loading' 也连），
   * 与 getItem 并行跑，省掉「先问类型、再连」的串行往返。等 docKind 落成 paper / webpage /
   * flowbase 等不走 Yjs 的类型时 providerKey 变空串，池会就地断开这条投机连接（不留孤儿 WS）。
   * 短命连接不会写脏数据：provider 只在 30s 定时检查且更新量超阈值时才 POST snapshot。
   */
  const yjsEligible =
    Boolean(id && authReady && authed) && !NON_YJS_DOC_KINDS.includes(docKind);
  const docSessionKey = makeDocSessionKey(id, conversationId);
  const providerKey =
    yjsEligible && wsServerUrl
      ? [id, String(conversationId || '').trim(), wsServerUrl, (token || '').trim()].join(' ')
      : '';
  const docSession = acquireDocSession(docSessionKey, providerKey, (poolYdoc) => {
    const cid = String(conversationId || '').trim();
    return new FastapiWSProvider({
      serverUrl: wsServerUrl,
      docId: id,
      ydoc: poolYdoc,
      debug: false,
      accessToken: (token || '').trim(),
      snapshotSearch: cid ? `?conversation_id=${encodeURIComponent(cid)}` : '',
      getSnapshotHeaders: () => getAuthHeadersRef.current(),
      collabUser:
        collabUserRef.current && collabUserRef.current.id
          ? {
              id: String(collabUserRef.current.id),
              nickname:
                typeof collabUserRef.current.nickname === 'string'
                  ? collabUserRef.current.nickname
                  : '',
            }
          : null,
    });
  });
  const ydoc = docSession.ydoc;
  const provider = docSession.provider;

  /** 引用计数：挂载期间保住会话，卸载后延迟销毁（见池里的 DISPOSE_DELAY_MS） */
  useEffect(() => retainDocSession(docSessionKey), [docSessionKey]);

  useEffect(() => {
    if (!yjsEligible || !httpRoot) return undefined;
    const ac = new AbortController();
    const cid = String(conversationId || '').trim();
    const q = cid ? `?conversation_id=${encodeURIComponent(cid)}` : '';
    (async () => {
      try {
        const res = await fetch(`${httpRoot}/doc/${encodeURIComponent(id)}/snapshot${q}`, {
          headers: getAuthHeaders(),
          signal: ac.signal,
        });
        /*
         * 404 = 服务端明确「这个文档还没有任何内容」—— 与 200 一样是关于内容有无的**确定性答复**，
         * 必须上报。新建文档正是这条路径：快照 404、空文档 WS 也不推帧，
         * 若不上报就要干等编辑器侧的长兜底超时，这期间 editor.children 是 []，编辑器只能保持只读空白。
         * 上报后 seed 立刻执行 —— 语义是「服务端确认没内容，可以放心 seed」，
         * 而不是「还没同步就抢着写」，与 hydration 闸门的初衷一致。
         */
        if (res.status === 404) {
          provider?.markSynced?.('snapshot-404');
          return;
        }
        // 其余非 2xx（401/403/5xx…）不是关于「文档有没有内容」的答复，可能只是鉴权或后端故障，
        // 不上报，留给 WS 首帧或编辑器侧长兜底；网络失败/abort 走下面的 catch，同样不上报。
        if (!res.ok) return;
        const buf = new Uint8Array(await res.arrayBuffer());
        if (buf.byteLength > 0) {
          Y.applyUpdate(ydoc, buf);
        }
        /*
         * 200 即服务端已就本文档给出答复：有内容是答复，**明确为空也是答复**。
         * 编辑器拿这个信号区分「文档确实是空的」与「还没同步」，据此才敢往空文档写占位块。
         */
        provider?.markSynced?.('snapshot');
      } catch {
        /* 忽略 */
      }
    })();
    return () => ac.abort();
  }, [yjsEligible, id, conversationId, ydoc, provider, getAuthHeaders, httpRoot]);


  useEffect(() => {
    if (!provider || !collabUser?.id) return;
    provider.setUser({
      id: String(collabUser.id),
      nickname: typeof collabUser.nickname === 'string' ? collabUser.nickname : '',
    });
  }, [provider, collabUser?.id, collabUser?.nickname]);

  const paperSubdocEffectiveId = useMemo(() => {
    if (docKind !== 'paper' || subdocActiveTab === 'main') return null;
    return subdocActiveTab;
  }, [docKind, subdocActiveTab]);

  const paperSubdocEffectiveType = useMemo(() => {
    if (docKind !== 'paper' || subdocActiveTab === 'main') return null;
    return anchorSubdocs.find((s) => s.id === subdocActiveTab)?.type || null;
  }, [docKind, subdocActiveTab, anchorSubdocs]);

  const richFocusAnchorRequest =
    focusAnchorRequest && focusAnchorRequest.docId === id ? focusAnchorRequest : null;
  const paperEmbedRichFocusRequest =
    focusAnchorRequest && focusAnchorRequest.docId === paperSubdocEffectiveId ? focusAnchorRequest : null;

  /** Cowriter 内仅对富文本 subdoc 建 Yjs（与主文档会话一致）；听写 subdoc 见下方占位 */
  const paperSubdocYjsId = useMemo(() => {
    if (!paperSubdocEffectiveId || paperSubdocEffectiveType !== 'document') {
      return null;
    }
    return paperSubdocEffectiveId;
  }, [paperSubdocEffectiveId, paperSubdocEffectiveType]);

  const paperSubdocYdoc = useMemo(() => new Y.Doc(), [paperSubdocYjsId || '']);

  useEffect(() => {
    if (docKind !== 'paper' || subdocActiveTab === 'main') {
      setNestedPaperPdfUrl('');
      setNestedPaperMeta(null);
      return undefined;
    }
    if (paperSubdocEffectiveType !== 'paper' || !paperSubdocEffectiveId) {
      setNestedPaperPdfUrl('');
      setNestedPaperMeta(null);
      return undefined;
    }
    let cancelled = false;
    (async () => {
      try {
        const item = await treeManager.getItem(paperSubdocEffectiveId);
        if (cancelled || !item) return;
        const meta = item.meta || {};
        setNestedPaperPdfUrl(typeof meta.pdf_url === 'string' ? meta.pdf_url : '');
        setNestedPaperMeta(typeof meta === 'object' ? meta : {});
      } catch {
        if (!cancelled) {
          setNestedPaperPdfUrl('');
          setNestedPaperMeta({});
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [docKind, subdocActiveTab, paperSubdocEffectiveType, paperSubdocEffectiveId, treeManager]);

  useEffect(() => {
    if (paperSubdocEffectiveType !== 'webpage' || !paperSubdocEffectiveId) {
      setSubdocWebPageUrl('');
      setSubdocWebPageMode('iframe');
      return undefined;
    }
    let cancelled = false;
    (async () => {
      try {
        const item = await treeManager.getItem(paperSubdocEffectiveId);
        if (cancelled || !item) return;
        const meta = item.meta || {};
        setSubdocWebPageUrl(meta.url || '');
        setSubdocWebPageMode(meta.mode || 'iframe');
      } catch {
        if (!cancelled) {
          setSubdocWebPageUrl('');
          setSubdocWebPageMode('iframe');
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [paperSubdocEffectiveType, paperSubdocEffectiveId, treeManager]);

  useEffect(() => {
    if (!paperSubdocYjsId || !authReady || !authed || !httpRoot) return undefined;
    const ac = new AbortController();
    const cid = String(conversationId || '').trim();
    const q = cid ? `?conversation_id=${encodeURIComponent(cid)}` : '';
    (async () => {
      try {
        const res = await fetch(`${httpRoot}/doc/${encodeURIComponent(paperSubdocYjsId)}/snapshot${q}`, {
          headers: getAuthHeaders(),
          signal: ac.signal,
        });
        // 同主文档：404 是「确认没内容」的确定性答复，要上报；其余非 2xx 不是，不上报。
        // 读 ref 而非 paperSubdocProvider 变量：后者声明在本 effect 之后，进不了依赖数组。
        if (res.status === 404) {
          paperSubdocProviderCacheRef.current?.provider?.markSynced?.('snapshot-404');
          return;
        }
        if (!res.ok) return;
        const buf = new Uint8Array(await res.arrayBuffer());
        if (buf.byteLength > 0) {
          Y.applyUpdate(paperSubdocYdoc, buf);
        }
        // 200 即服务端已答复，编辑器据此才敢往空文档写占位块。
        // paperSubdocYdoc 是 per-mount 新建的（非池化），这条路径比主文档更容易撞上"未同步即判空"。
        paperSubdocProviderCacheRef.current?.provider?.markSynced?.('snapshot');
      } catch {
        /* ignore */
      }
    })();
    return () => ac.abort();
  }, [paperSubdocYjsId, paperSubdocYdoc, conversationId, getAuthHeaders, authReady, authed, httpRoot]);

  /** 内嵌 doc 的 provider：与主文档同一套渲染期同步取/建，避免切进内嵌文档时先闪一帧「加载中…」 */
  const paperSubdocProviderCacheRef = useRef(null);
  const paperSubdocProviderKey =
    paperSubdocYjsId && authReady && authed && wsServerUrl
      ? [paperSubdocYjsId, String(conversationId || '').trim(), wsServerUrl, (token || '').trim()].join(' ')
      : '';
  const paperSubdocProvider = useMemo(() => {
    const cached = paperSubdocProviderCacheRef.current;
    if (cached && cached.key === paperSubdocProviderKey) return cached.provider;
    if (cached) {
      paperSubdocProviderCacheRef.current = null;
      try {
        cached.provider.destroy?.();
      } catch {
        /* ignore */
      }
    }
    if (!paperSubdocProviderKey) return null;
    const cid = String(conversationId || '').trim();
    const p = new FastapiWSProvider({
      serverUrl: wsServerUrl,
      docId: paperSubdocYjsId,
      ydoc: paperSubdocYdoc,
      debug: false,
      accessToken: (token || '').trim(),
      snapshotSearch: cid ? `?conversation_id=${encodeURIComponent(cid)}` : '',
      getSnapshotHeaders: () => getAuthHeadersRef.current(),
      collabUser:
        collabUserRef.current && collabUserRef.current.id
          ? {
              id: String(collabUserRef.current.id),
              nickname:
                typeof collabUserRef.current.nickname === 'string'
                  ? collabUserRef.current.nickname
                  : '',
            }
          : null,
    });
    paperSubdocProviderCacheRef.current = { key: paperSubdocProviderKey, provider: p };
    return p;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 同主文档：key 已涵盖全部创建入参
  }, [paperSubdocProviderKey, paperSubdocYdoc]);

  useEffect(
    () => () => {
      const c = paperSubdocProviderCacheRef.current;
      if (!c) return;
      paperSubdocProviderCacheRef.current = null;
      try {
        c.provider.destroy?.();
      } catch {
        /* ignore */
      }
    },
    [],
  );

  useEffect(() => {
    if (!paperSubdocProvider || !collabUser?.id) return;
    paperSubdocProvider.setUser({
      id: String(collabUser.id),
      nickname: typeof collabUser.nickname === 'string' ? collabUser.nickname : '',
    });
  }, [paperSubdocProvider, collabUser?.id, collabUser?.nickname]);

  const paperSubdocYjsData = useMemo(() => {
    if (!paperSubdocYjsId || !paperSubdocProvider || paperSubdocEffectiveType !== 'document') {
      return null;
    }
    return { ydoc: paperSubdocYdoc, provider: paperSubdocProvider };
  }, [
    paperSubdocYjsId,
    paperSubdocProvider,
    paperSubdocEffectiveType,
    paperSubdocYdoc,
  ]);

  const paperSubdocEmbed = useMemo(() => {
    if (docKind !== 'paper' || subdocActiveTab === 'main') return null;
    const loading = (
      <div
        style={{
          padding: '40px',
          textAlign: 'center',
          color: 'rgba(55, 53, 47, 0.6)',
        }}
      >
        <p>加载中…</p>
      </div>
    );
    if (!paperSubdocEffectiveType) return loading;
    if (paperSubdocEffectiveType === 'transcription') {
      const openInFlowdoc = FLOWDOC_ORIGIN && id ? `${FLOWDOC_ORIGIN}/${id}` : '';
      return (
        <div
          className="cowriter-doc-pane-placeholder"
          style={{
            padding: '40px',
            textAlign: 'center',
            color: 'rgba(55, 53, 47, 0.65)',
          }}
        >
          <p>听写型内嵌文档需在 FlowDoc 全屏中编辑与播放。</p>
          {openInFlowdoc ? (
            <a href={openInFlowdoc} target="_blank" rel="noopener noreferrer" className="cowriter-doc-pane-external-link">
              在 FlowDoc 打开主文档
            </a>
          ) : null}
        </div>
      );
    }
    if (paperSubdocEffectiveType === 'document') {
      if (!paperSubdocYjsData) return loading;
      /*
       * 内嵌 doc 的选区引用：在转发给 Chat 之前注入宿主 paper 的 id 与标题。
       * 内嵌 doc 不在 Cowriter 侧栏树里，单凭 subdoc id 让 agent 回溯宿主 paper 是查不到的，
       * 也就读不到宿主 paper 的 PDF/相邻章节；带上 host_doc_id 后 agent 既能 read 选区原文走
       * subdoc id，又能从 host_doc_id 拉宿主上下文。
       */
      const subdocTitleHint = subdocNamesById[paperSubdocEffectiveId] || '';
      const wrappedPickSelectionForEmbed =
        typeof onPickSelectionAsChatRef === 'function'
          ? (payload) =>
              onPickSelectionAsChatRef({
                ...payload,
                hostDocId: id,
                hostDocType: docKind === 'paper' ? 'paper' : undefined,
                hostTitle: paperHostTitle || '',
              })
          : null;
      /*
       * 大纲与编辑器平级放进 core 的 .paper-subdoc-embed（它已是 overflow-y:auto）：
       * 不另插一层 div —— 既不产生双层滚动，也保住 core 那条 `.paper-subdoc-embed > .editor-wrapper`
       * 版心规则（中间插 div 会让子代选择器失配，960px 居中与内距全丢）。
       * 钉住线所需的变量契约见 Chat.css 的 .paper-subdoc-embed 块。
       */
      return (
        <>
          <FloatingOutline
            scrollContainerRef={paperSubdocScrollRef}
            editorContentRef={paperSubdocContentRef}
          />
          <RichEditor
            ydoc={paperSubdocYjsData.ydoc}
            provider={paperSubdocYjsData.provider}
            docId={paperSubdocEffectiveId}
            contentRef={paperSubdocContentCb}
            initialDocTitle={subdocTitleHint || undefined}
            focusAnchorRequest={paperEmbedRichFocusRequest}
            onFocusAnchorHandled={onFocusAnchorHandled}
            editorPaneHidden={hidden}
            chromeTextPreset={chromeTextPreset}
            viewerUserId={collabUser?.id ? String(collabUser.id) : null}
            onPickSelectionAsChatRef={wrappedPickSelectionForEmbed}
          />
        </>
      );
    }
    if (paperSubdocEffectiveType === 'webpage') {
      return (
        <WebPageEditor url={subdocWebPageUrl} mode={subdocWebPageMode} docId={paperSubdocEffectiveId} />
      );
    }
    if (paperSubdocEffectiveType === 'paper') {
      return (
        <PaperEditor
          docId={paperSubdocEffectiveId}
          pdfUrl={nestedPaperPdfUrl}
          paperMeta={nestedPaperMeta}
          onPdfUrlChange={setNestedPaperPdfUrl}
          onPaperMetaChange={(meta) =>
            setNestedPaperMeta(meta && typeof meta === 'object' ? meta : {})
          }
          getAuthHeaders={getAuthHeaders}
          serverBaseUrl={serverBaseUrl}
          viewModeTogglePlacement="bottom"
        />
      );
    }
    return (
      <div
        style={{
          padding: '40px',
          textAlign: 'center',
          color: 'rgba(55, 53, 47, 0.6)',
        }}
      >
        <p>暂不支持该类型的内嵌文档</p>
      </div>
    );
  }, [
    docKind,
    subdocActiveTab,
    paperSubdocEffectiveType,
    paperSubdocEffectiveId,
    paperSubdocYjsData,
    paperSubdocScrollRef,
    paperSubdocContentCb,
    hidden,
    chromeTextPreset,
    collabUser?.id,
    subdocWebPageUrl,
    subdocWebPageMode,
    nestedPaperPdfUrl,
    nestedPaperMeta,
    getAuthHeaders,
    serverBaseUrl,
    id,
    paperEmbedRichFocusRequest,
    onFocusAnchorHandled,
    subdocNamesById,
    paperHostTitle,
    onPickSelectionAsChatRef,
  ]);

  const externalHref = FLOWDOC_ORIGIN && id ? `${FLOWDOC_ORIGIN}/${id}` : '';

  if (!id) return null;

  let body = null;
  if (!missingTokenMsg) {
    if (docKind === 'loading') {
      body = (
        <div className="cowriter-doc-pane-placeholder" aria-busy="true">
          <p>正在加载文档…</p>
        </div>
      );
    } else if (docKind === 'error') {
      body = (
        <div className="cowriter-doc-pane-placeholder cowriter-doc-pane-error">
          <p>{docLoadError}</p>
        </div>
      );
    } else if (docKind === 'unsupported') {
      body = (
        <div className="cowriter-doc-pane-placeholder">
          <p className="cowriter-doc-pane-empty">此文档类型暂不能在 Cowriter 中打开（当前支持富文本与 Paper）。</p>
        </div>
      );
    } else if (docKind === 'paper') {
      body = (
        <div className="cowriter-doc-pane-body cowriter-doc-pane-body--paper cowriter-doc-session-body">
          <PaperEditor
            docId={id}
            pdfUrl={paperPdfUrl}
            paperMeta={paperMeta}
            onPdfUrlChange={setPaperPdfUrl}
            onPaperMetaChange={setPaperMeta}
            getAuthHeaders={getAuthHeaders}
            serverBaseUrl={serverBaseUrl}
            viewModeTogglePlacement={hidden ? 'bottom' : paperViewModeTogglePlacement}
            paperHeaderSlotId={paperHeaderSlotId}
            paperSubdocEmbed={paperSubdocEmbed}
            flowdocAnchorSubdocs={anchorSubdocs}
            flowdocSubdocNamesById={subdocNamesById}
            flowdocSubdocActiveTab={subdocActiveTab}
            onFlowdocSubdocTab={setSubdocActiveTab}
            flowdocGuestRead={false}
            flowdocSubdocMenuOpenId={subdocTabMenuOpenId}
            flowdocSetSubdocMenuId={setSubdocTabMenuOpenId}
          />
        </div>
      );
    } else if (docKind === 'flowbase') {
      // 注入宿主鉴权，供 submodule 内 FlowBaseView 的模块级 apiFetch 使用
      setFlowBaseAuthProvider(getAuthHeaders);
      body = (
        <div className="cowriter-doc-pane-body cowriter-doc-pane-body--flowbase cowriter-doc-session-body">
          <FlowBaseView
            baseId={flowbaseBaseId}
            docId={id}
          />
        </div>
      );
    } else if (docKind === 'transcription') {
      // 顶层 transcription：只读播放（TranscriptionEditor 无 readOnly prop，播放态由组件内部提供）；
      // 与富文本共用 ydoc / WS provider。内嵌 transcription 子文档仍走上方占位（分栏内无法编辑）。
      body = (
        <div className="cowriter-doc-pane-body cowriter-doc-pane-body--rich cowriter-doc-session-body">
          <div className="cowriter-rich-editor-wrap">
            <TranscriptionEditor
              ydoc={ydoc}
              provider={provider}
              docId={id}
              treeManager={treeManager}
              chromeTextPreset={chromeTextPreset}
              onReady={editorSkeleton.onEditorReady}
            />
          </div>
          {editorSkeleton.mounted ? (
            <div
              className={`cowriter-doc-pane-skeleton${
                editorSkeleton.ready ? ' cowriter-doc-pane-skeleton--done' : ''
              }`}
              aria-busy={editorSkeleton.ready ? undefined : 'true'}
            >
              <EditorSkeleton chromeTextPreset={chromeTextPreset} />
            </div>
          ) : null}
        </div>
      );
    } else if (docKind === 'rich') {
      body = (
        <div className="cowriter-doc-pane-body cowriter-doc-pane-body--rich cowriter-doc-session-body">
          <div className="cowriter-rich-editor-wrap" ref={richScrollWrapRef}>
            {/* 浮动标题大纲：挂在滚动容器层级（此 wrap），动态测量 gutter；见 FloatingOutline.jsx */}
            <FloatingOutline
              scrollContainerRef={richScrollWrapRef}
              editorContentRef={richContentRef}
            />
            <RichEditor
              ydoc={ydoc}
              provider={provider}
              docId={id}
              treeManager={treeManager}
              contentRef={richContentRef}
              initialDocTitle={richDocTreeTitle != null ? richDocTreeTitle : undefined}
              focusAnchorRequest={richFocusAnchorRequest}
              onFocusAnchorHandled={onFocusAnchorHandled}
              editorPaneHidden={hidden}
              chromeTextPreset={chromeTextPreset}
              viewerUserId={collabUser?.id ? String(collabUser.id) : null}
              onPickSelectionAsChatRef={onPickSelectionAsChatRef}
              onReady={editorSkeleton.onEditorReady}
            />
          </div>
          {editorSkeleton.mounted ? (
            <div
              className={`cowriter-doc-pane-skeleton${
                editorSkeleton.ready ? ' cowriter-doc-pane-skeleton--done' : ''
              }`}
              aria-busy={editorSkeleton.ready ? undefined : 'true'}
            >
              <EditorSkeleton chromeTextPreset={chromeTextPreset} />
            </div>
          ) : null}
        </div>
      );
    }
  }

  return (
    <>
      <div
        className="cowriter-doc-session-layer"
        role="tabpanel"
        aria-labelledby={`cowriter-tab-${id}`}
        hidden={hidden}
      >
        {missingTokenMsg ? (
          <div className="cowriter-doc-pane-body cowriter-doc-pane-body--rich cowriter-doc-session-body">
            <div className="cowriter-doc-pane-placeholder cowriter-doc-pane-error">
              <p>{missingTokenMsg}</p>
            </div>
          </div>
        ) : (
          body
        )}
        {externalHref ? (
          <a
            href={externalHref}
            target="_blank"
            rel="noopener noreferrer"
            className="cowriter-doc-open-in-flowdoc"
            aria-label="在 FlowDoc 里打开此文档"
          >
            <svg
              className="cowriter-doc-open-in-flowdoc-icon"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden
            >
              <path d="M12 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-7" />
              <path d="M8 13h5" />
              <path d="M8 17h3" />
              <path d="M16 8l6-6" />
              <path d="M16 2h6v6" />
            </svg>
            <span className="cowriter-doc-open-in-flowdoc-tip" role="tooltip">
              <span className="cowriter-doc-open-in-flowdoc-tip-label">FlowDoc</span>
              <span className="cowriter-doc-open-in-flowdoc-tip-text">在新标签页用 FlowDoc 打开此文档</span>
            </span>
          </a>
        ) : null}
      </div>
      {subdocTabMenuOpenId && subdocTabMenuPlacement
        ? createPortal(
            <div
              ref={subdocTabMenuDropdownRef}
              className="webpage-header-subtab-dropdown cowriter-paper-subdoc-tab-dropdown"
              style={{
                top: subdocTabMenuPlacement.top,
                right: subdocTabMenuPlacement.right,
              }}
              role="menu"
              onClick={(e) => e.stopPropagation()}
            >
              <button
                type="button"
                role="menuitem"
                className="webpage-header-subtab-dropdown__item"
                onClick={() => void handleRenameSubdoc(subdocTabMenuOpenId)}
              >
                重命名…
              </button>
              <button
                type="button"
                role="menuitem"
                className="webpage-header-subtab-dropdown__item"
                onClick={() => {
                  const sid = subdocTabMenuOpenId;
                  const wasViewing = subdocActiveTab === sid;
                  setSubdocTabMenuOpenId(null);
                  if (!sid) return;
                  if (!window.confirm(PROMOTE_SUBDOC_CONFIRM_MSG)) return;
                  void handleConfirmPromoteSubdoc(sid, wasViewing);
                }}
              >
                转为普通文档…
              </button>
              <button
                type="button"
                role="menuitem"
                className="webpage-header-subtab-dropdown__item webpage-header-subtab-dropdown__item--danger"
                onClick={() => void handleDeleteSubdoc(subdocTabMenuOpenId)}
              >
                删除…
              </button>
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

function CowriterSingleDocSession(props) {
  const id = typeof props.docId === 'string' ? props.docId.trim() : '';
  if (isCowriterCreateDraftDocId(id)) {
    return (
      <CowriterLocalDraftSession
        docId={id}
        hidden={props.hidden}
        localDraftMarkdown={props.localDraftMarkdown}
        chromeTextPreset={props.chromeTextPreset}
      />
    );
  }
  return <CowriterConnectedDocSession {...props} />;
}

/**
 * Cowriter 左侧：支持多文档标签；顶栏（标签 + 关闭）悬浮在正文之上。
 */
export default function CowriterDocPane({
  openDocIds,
  activeDocId,
  conversationId,
  conversationTitleById = null,
  agentDisplayName = '',
  serverBaseUrl = '',
  getAuthHeaders,
  token,
  authenticated,
  onSelectDoc,
  onOpenDoc,
  onCloseDoc,
  onClosePane,
  focusAnchorRequest,
  onFocusAnchorHandled,
  pendingSubdocTab = null,
  onConsumePendingSubdocTab,
  chromeTextPreset,
  onChromeTextPresetChange,
  tabTitleOverrides = {},
  localDraftMarkdownByDocId = {},
  collabUser = null,
  hideInlineTreeUI = false,
  // 左区顶栏模式切换下拉（对齐 Desktop / cocoder / coplanner）：三态互切，与顶部全局切换器等价。
  layoutMode,
  onSelectLayoutMode,
  activeLayoutModes,
  /** 选区→聊天引用：可选回调；签名 ({ docId, title, selectionMd }) => void */
  onPickSelectionAsChatRef = null,
  /** 全文→聊天引用：可选回调；签名 (docId, { label }) => void。tab 右键菜单"引用全文到对话"启用条件 */
  onPickDocAsChatRef = null,
  /** 可选：为加密对话生成 X-Flops-K-Conv-Wire 供草稿区跨对话授权树查询 */
  getKConvWire = null,
}) {
  const ids = useMemo(() => (Array.isArray(openDocIds) ? openDocIds : []), [openDocIds]);
  useDeletedTreeTabs(ids, onCloseDoc);
  // 文档面板懒挂载：只挂载「当前活动 + 曾经被切到过」的文档 session，避免一次性
  // 把所有打开文档都挂起来（每个都拉 snapshot + 开 Yjs websocket）。切到某 tab 才挂载，
  // 之后保持挂载（再切回即时，不重拉）。
  const [activatedDocIds, setActivatedDocIds] = useState(() => new Set());
  useEffect(() => {
    const aid = String(activeDocId || '').trim();
    if (!aid) return;
    setActivatedDocIds((prev) => {
      if (prev.has(aid)) return prev;
      const next = new Set(prev);
      next.add(aid);
      return next;
    });
  }, [activeDocId]);
  const cowriterPaperHeaderSlotId = useMemo(
    () => `cowriter-paper-header-${String(conversationId || '').replace(/[^a-zA-Z0-9_-]/g, '_')}`,
    [conversationId],
  );
  /** PDF/HTML 切换胶囊：始终走顶栏 portal；多文档时由 CSS 把胶囊下移到 tab 行下方，避开文档切换 */
  const paperViewModeTogglePlacement = 'header';
  const tabsScrollRef = useRef(null);
  const tabsTrackRef = useRef(null);
  const paneRef = useRef(null);
  const [treeSidebarOpen, setTreeSidebarOpen] = useState(false);
  const [tabsScrollOverflowing, setTabsScrollOverflowing] = useState(false);
  /** 文档区内向下滚 → tab 收矮；向上滚 → 还原。切会话/换文档时回正常状态。 */
  const [tabsCollapsed, setTabsCollapsed] = useState(false);
  /** collapsed 状态下 paper 胶囊左对齐 active tab 左边的像素偏移；null = 未测量/不适用 */
  const [paperHeaderLeftPx, setPaperHeaderLeftPx] = useState(null);
  const [flowdocToast, setFlowdocToast] = useState({ isOpen: false, message: '', type: 'info' });
  const [textPresetMenuPos, setTextPresetMenuPos] = useState(null);
  const textPresetMenuRef = useRef(null);
  /** 顶部 tab 右键菜单：null 或 {docId, x, y}（视口坐标，已 clamp） */
  const [tabCtxMenu, setTabCtxMenu] = useState(null);
  const tabCtxMenuRef = useRef(null);

  useEffect(() => {
    setTabsCollapsed(false);
  }, [conversationId, activeDocId]);

  useEffect(() => {
    const el = paneRef.current;
    if (!el) return undefined;
    // 粘滞：仅在文档真实滚动（scroll 事件）后才把 wheel 的 deltaY 计入累加器；
    // 同向累计到阈值才切换；方向反转 / IDLE 无事件 → 清零。
    // 双阈值：向下收起更敏感，向上展开更迟钝；额外：滚到顶时向上 wheel 立即展开。
    const COLLAPSE_THRESHOLD = 120;
    const EXPAND_THRESHOLD = 700;
    const IDLE_MS = 800;
    const PENDING_MS = 150;
    let acc = 0;
    let lastDir = 0;
    let idleTimer = null;
    let pending = 0;
    let pendingTimer = null;
    const reset = () => {
      acc = 0;
      lastDir = 0;
    };
    const findScrollAncestor = (start) => {
      let n = start;
      while (n && n !== el && n.nodeType === 1) {
        if (n.scrollHeight > n.clientHeight) {
          const cs = window.getComputedStyle(n);
          if (cs.overflowY === 'auto' || cs.overflowY === 'scroll') return n;
        }
        n = n.parentElement;
      }
      return null;
    };
    const onWheel = (e) => {
      const d = e.deltaY;
      if (Math.abs(d) < 1) return;
      // 向上 wheel 且文档已到顶：立刻展开（不走累计、也不依赖 scroll 事件）
      if (d < 0) {
        const sc = findScrollAncestor(e.target);
        if (sc && sc.scrollTop <= 0) {
          setTabsCollapsed(false);
          acc = 0;
          lastDir = 0;
          pending = 0;
          if (pendingTimer) {
            clearTimeout(pendingTimer);
            pendingTimer = null;
          }
          return;
        }
      }
      pending += d;
      if (pendingTimer) clearTimeout(pendingTimer);
      pendingTimer = setTimeout(() => {
        pending = 0;
        pendingTimer = null;
      }, PENDING_MS);
    };
    const onScrollCapture = () => {
      const d = pending;
      if (d === 0) return;
      pending = 0;
      if (pendingTimer) {
        clearTimeout(pendingTimer);
        pendingTimer = null;
      }
      const dir = d > 0 ? 1 : -1;
      if (dir !== lastDir) {
        acc = 0;
        lastDir = dir;
      }
      acc += d;
      if (idleTimer) clearTimeout(idleTimer);
      idleTimer = setTimeout(reset, IDLE_MS);
      if (acc >= COLLAPSE_THRESHOLD) {
        setTabsCollapsed(true);
        acc = 0;
      } else if (acc <= -EXPAND_THRESHOLD) {
        setTabsCollapsed(false);
        acc = 0;
      }
    };
    el.addEventListener('wheel', onWheel, { passive: true });
    // scroll 不冒泡，用 capture 捕获子树任意元素的 scroll
    el.addEventListener('scroll', onScrollCapture, true);
    return () => {
      el.removeEventListener('wheel', onWheel);
      el.removeEventListener('scroll', onScrollCapture, true);
      if (idleTimer) clearTimeout(idleTimer);
      if (pendingTimer) clearTimeout(pendingTimer);
    };
  }, []);

  /**
   * collapsed 时 paper 胶囊固定 150px：内容窄→CSS 居中；溢出→横向滚。
   * 滚动条隐藏，wheel 仅在 pill 实际溢出时拦截转横向并 stopPropagation，
   * 避免在 pill 上滚动误触发 pane 的 collapse/expand。
   */
  useEffect(() => {
    if (!tabsCollapsed) return undefined;
    const paneEl = paneRef.current;
    if (!paneEl) return undefined;
    const slot = paneEl.querySelector(`#${CSS.escape(cowriterPaperHeaderSlotId)}`);
    if (!slot) return undefined;
    let pill = null;
    const onWheel = (e) => {
      if (!pill) return;
      if (pill.scrollWidth <= pill.clientWidth + 1) return;
      const dx = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY;
      if (!dx) return;
      e.preventDefault();
      e.stopPropagation();
      pill.scrollLeft += dx;
    };
    const attach = () => {
      const next = slot.querySelector('.paper-view-mode-pill');
      if (next === pill) return;
      if (pill) pill.removeEventListener('wheel', onWheel);
      pill = next;
      if (pill) pill.addEventListener('wheel', onWheel, { passive: false });
    };
    attach();
    const mo = new MutationObserver(attach);
    mo.observe(slot, { childList: true, subtree: true });
    return () => {
      mo.disconnect();
      if (pill) pill.removeEventListener('wheel', onWheel);
    };
  }, [tabsCollapsed, cowriterPaperHeaderSlotId]);

  /**
   * collapsed + 多文档时，把 paper 胶囊水平左端对齐到 active tab 按钮左边。
   * 监听 tab 横向滚动 / 窗口尺寸 / active 切换；以 CSS 变量下发，CSS 负责定位与过渡。
   *
   * 关键：paper-header-center 是 .cowriter-doc-floating-bar 的子（absolute），它的 left
   * 是相对 floating-bar 的 padding edge 算，不是相对 pane；所以测量必须减 floating-bar.left。
   */
  useLayoutEffect(() => {
    if (!tabsCollapsed || ids.length <= 1) {
      setPaperHeaderLeftPx(null);
      return undefined;
    }
    const paneEl = paneRef.current;
    if (!paneEl) return undefined;
    const aid = String(activeDocId || '').trim();
    if (!aid) {
      setPaperHeaderLeftPx(null);
      return undefined;
    }
    let raf = 0;
    const measure = () => {
      const floatingBar = paneEl.querySelector('.cowriter-doc-floating-bar');
      const tabBtn = paneEl.querySelector(`#cowriter-tab-${CSS.escape(aid)}`);
      const seg = tabBtn?.closest('.cowriter-doc-tab-segment');
      if (!floatingBar || !seg) {
        setPaperHeaderLeftPx(null);
        return;
      }
      const a = seg.getBoundingClientRect();
      const f = floatingBar.getBoundingClientRect();
      const next = Math.max(0, Math.round(a.left - f.left));
      setPaperHeaderLeftPx((prev) => (prev === next ? prev : next));
    };
    const schedule = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(measure);
    };
    // 先同步测一次；再 rAF 复测，覆盖 collapse transition 引起的子树尺寸变化
    measure();
    schedule();
    const scrollEl = tabsScrollRef.current;
    scrollEl?.addEventListener('scroll', schedule, { passive: true });
    window.addEventListener('resize', schedule);
    let ro;
    if (typeof ResizeObserver !== 'undefined' && tabsTrackRef.current) {
      ro = new ResizeObserver(schedule);
      ro.observe(tabsTrackRef.current);
    }
    return () => {
      cancelAnimationFrame(raf);
      scrollEl?.removeEventListener('scroll', schedule);
      window.removeEventListener('resize', schedule);
      ro?.disconnect();
    };
  }, [tabsCollapsed, activeDocId, ids, tabsScrollOverflowing]);

  useEffect(() => {
    if (!textPresetMenuPos) return undefined;
    const onEsc = (ev) => {
      if (ev.key === 'Escape') setTextPresetMenuPos(null);
    };
    const onPointerDown = (ev) => {
      if (textPresetMenuRef.current?.contains(ev.target)) return;
      setTextPresetMenuPos(null);
    };
    const t = window.setTimeout(() => {
      document.addEventListener('pointerdown', onPointerDown, true);
    }, 0);
    window.addEventListener('keydown', onEsc);
    return () => {
      window.clearTimeout(t);
      document.removeEventListener('pointerdown', onPointerDown, true);
      window.removeEventListener('keydown', onEsc);
    };
  }, [textPresetMenuPos]);

  const handleDocStackContextMenu = useCallback((e) => {
    if (e.target.closest('.cowriter-doc-open-in-flowdoc')) return;
    e.preventDefault();
    const { x, y } = clampCowriterTextPresetMenuPos(e.clientX, e.clientY);
    setTextPresetMenuPos({ x, y });
  }, []);

  const handleTabContextMenu = useCallback((docId, payload) => {
    if (!docId) return;
    const rect = payload?.rect;
    if (!rect) return;
    const label = String(payload?.label || '').trim() || docId;
    const pad = 8;
    const menuW = 200;
    const menuH = 132;
    const vw = typeof window !== 'undefined' ? window.innerWidth : 800;
    const vh = typeof window !== 'undefined' ? window.innerHeight : 600;
    /** 菜单贴着 tab 左缘向右错开 18px、底缘下方 4px 开口；溢出视口时往里 clamp */
    const x = Math.min(Math.max(pad, rect.left + 18), vw - menuW - pad);
    const y = Math.min(Math.max(pad, rect.bottom + 4), vh - menuH - pad);
    setTabCtxMenu({ docId, label, x, y });
  }, []);

  useEffect(() => {
    if (!tabCtxMenu) return undefined;
    const onEsc = (ev) => {
      if (ev.key === 'Escape') setTabCtxMenu(null);
    };
    const onPointerDown = (ev) => {
      if (tabCtxMenuRef.current?.contains(ev.target)) return;
      setTabCtxMenu(null);
    };
    const t = window.setTimeout(() => {
      document.addEventListener('pointerdown', onPointerDown, true);
    }, 0);
    window.addEventListener('keydown', onEsc);
    return () => {
      window.clearTimeout(t);
      document.removeEventListener('pointerdown', onPointerDown, true);
      window.removeEventListener('keydown', onEsc);
    };
  }, [tabCtxMenu]);

  useEffect(() => {
    const handleFlowdocToast = (event) => {
      const detail = event?.detail || {};
      const message = typeof detail.message === 'string' ? detail.message : '';
      if (!message) return;
      const type = typeof detail.type === 'string' ? detail.type : 'info';
      setFlowdocToast({ isOpen: true, message, type });
    };
    window.addEventListener('flowdoc-toast', handleFlowdocToast);
    return () => window.removeEventListener('flowdoc-toast', handleFlowdocToast);
  }, []);

  const dismissFlowdocToast = useCallback(() => {
    setFlowdocToast((t) => ({ ...t, isOpen: false }));
  }, []);

  const treeBase = flowdocTxBase(serverBaseUrl);
  const paneTreeManager = useMemo(
    () =>
      new DocTreeManager({
        getAuthHeaders,
        getConversationId: () => String(conversationId || '').trim(),
        getKConvWire,
        treeScope: 'session',
        baseUrl: treeBase,
      }),
    [getAuthHeaders, conversationId, getKConvWire, treeBase],
  );

  const openDocFromTree = useCallback(
    (docId, e) => {
      const doc = typeof docId === 'string' ? docId.trim() : '';
      if (!doc) return;
      const keepTreeOpen = flowDocTreeClickKeepsSidebarOpen(e);
      if (typeof onOpenDoc === 'function') {
        onOpenDoc(doc);
      } else if (ids.includes(doc)) {
        onSelectDoc?.(doc);
      } else {
        return;
      }
      if (!keepTreeOpen) setTreeSidebarOpen(false);
    },
    [onOpenDoc, onSelectDoc, ids],
  );

  const openDocIdsKey = ids.join('\0');

  const syncTabsScrollOverflow = useCallback(() => {
    const el = tabsScrollRef.current;
    if (!el) return;
    const next = el.scrollWidth > el.clientWidth + 1;
    setTabsScrollOverflowing((prev) => (prev === next ? prev : next));
  }, []);

  useLayoutEffect(() => {
    const scrollEl = tabsScrollRef.current;
    const trackEl = tabsTrackRef.current;
    if (!scrollEl) return undefined;

    let raf = 0;
    const scheduleSync = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(syncTabsScrollOverflow);
    };

    scheduleSync();

    const ro = new ResizeObserver(scheduleSync);
    ro.observe(scrollEl);
    if (trackEl) ro.observe(trackEl);

    let mo;
    if (trackEl && typeof MutationObserver !== 'undefined') {
      mo = new MutationObserver(scheduleSync);
      mo.observe(trackEl, { subtree: true, childList: true, characterData: true });
    }

    return () => {
      cancelAnimationFrame(raf);
      ro.disconnect();
      mo?.disconnect();
    };
  }, [openDocIdsKey, activeDocId, conversationId, syncTabsScrollOverflow, tabsScrollOverflowing]);

  useEffect(() => {
    if (ids.length <= 1) return undefined;
    const el = tabsScrollRef.current;
    if (!el) return undefined;
    const onWheel = (e) => {
      if (el.scrollWidth <= el.clientWidth + 1) return;
      if (Math.abs(e.deltaY) < Math.abs(e.deltaX)) return;
      el.scrollLeft += e.deltaY;
      e.preventDefault();
    };
    el.addEventListener('wheel', onWheel, { passive: false });
    return () => el.removeEventListener('wheel', onWheel);
  }, [ids.length, tabsScrollOverflowing]);

  const visibleModeCount = Array.isArray(activeLayoutModes)
    ? SIDEBAR_MODES.filter((m) => activeLayoutModes.includes(m.key)).length
    : SIDEBAR_MODES.length;
  const inlineCatalogWidth = hideInlineTreeUI
    ? '0px'
    : visibleModeCount > 0
      ? `calc(${visibleModeCount + 1} * var(--cowriter-doc-tab-capsule-height) + ${Math.max(0, visibleModeCount - 1) * 2}px + 1px)`
      : 'var(--cowriter-doc-tab-capsule-height)';

  const docTabsTrack = (
    <div className="cowriter-doc-tabs-track" ref={tabsTrackRef}>
      {!hideInlineTreeUI ? (
        <div className="cowriter-doc-catalog-in-track cowriter-doc-catalog-in-track--combo cowriter-doc-catalog-in-track--capsule">
          <SidebarModeSwitcher
            mode={layoutMode}
            onSelectMode={onSelectLayoutMode}
            activeModes={activeLayoutModes}
            labels="none"
          />
          {visibleModeCount > 0 ? <span className="cowriter-doc-lead-divider" aria-hidden /> : null}
          <button
            type="button"
            className="cowriter-doc-catalog-inline-btn"
            onClick={() => setTreeSidebarOpen((v) => !v)}
            title="文档目录"
            aria-label="打开或关闭 FlowDoc 文档树"
            aria-expanded={treeSidebarOpen}
            aria-controls="cowriter-flowdoc-tree-panel"
          >
            <ListTree size={14} strokeWidth={2} aria-hidden />
          </button>
        </div>
      ) : null}
      {ids.length > 1
        ? ids.map((docId) => (
            <CowriterDocTabSegment
              key={docId}
              docId={docId}
              conversationId={conversationId}
              isActive={docId === activeDocId}
              onSelect={onSelectDoc}
              onCloseTab={onCloseDoc}
              allowClose
              labelOverride={tabTitleOverrides[docId]}
              onContextMenu={handleTabContextMenu}
            />
          ))
        : null}
    </div>
  );

  return (
    <aside
      ref={paneRef}
      className={`cowriter-doc-pane${
        !hideInlineTreeUI && treeSidebarOpen ? ' cowriter-doc-pane--flowdoc-tree-open' : ''
      }${tabsCollapsed ? ' cowriter-doc-pane--scroll-collapsed' : ''}${
        tabsCollapsed && paperHeaderLeftPx != null
          ? ' cowriter-doc-pane--paper-header-left-known'
          : ''
      }`}
      style={
        paperHeaderLeftPx != null
          ? { '--cowriter-paper-header-left': `${paperHeaderLeftPx}px` }
          : undefined
      }
      aria-label="文档区"
    >
      {!hideInlineTreeUI ? (
        <CowriterFlowDocTreeSidebar
          open={treeSidebarOpen}
          onClose={() => setTreeSidebarOpen(false)}
          treeManager={paneTreeManager}
          activeDocId={activeDocId}
          openDocIds={ids}
          onOpenDocument={openDocFromTree}
          draftsSectionMode="session"
          currentConversationId={conversationId}
          conversationTitleById={conversationTitleById}
          agentDisplayName={agentDisplayName}
          getAuthHeaders={getAuthHeaders}
        />
      ) : null}
      <div className="cowriter-doc-floating-bar">
        <div
          className={`cowriter-doc-paper-header-center${
            ids.length > 1 ? ' cowriter-doc-paper-header-center--with-tabs' : ''
          }`}
          aria-hidden="true"
        >
          <div id={cowriterPaperHeaderSlotId} className="flowdoc-paper-header-slot" />
        </div>
        <div className="cowriter-doc-tabs" role="tablist" aria-label="已打开的文档">
          {tabsScrollOverflowing ? (
            <div className="cowriter-doc-tabs-scroll-shell">
              <div
                className="cowriter-doc-tabs-scroll cowriter-doc-tabs-scroll--overflowing"
                ref={tabsScrollRef}
                style={{
                  '--tab-count': ids.length > 1 ? ids.length : 0,
                  '--tab-catalog-w': inlineCatalogWidth,
                }}
              >
                {docTabsTrack}
              </div>
            </div>
          ) : (
            <div
              className="cowriter-doc-tabs-scroll"
              ref={tabsScrollRef}
              style={{
                '--tab-count': ids.length > 1 ? ids.length : 0,
                '--tab-catalog-w': inlineCatalogWidth,
              }}
            >
              {docTabsTrack}
            </div>
          )}
        </div>
        <div className="cowriter-doc-close-slot">
          <button
            type="button"
            className="cowriter-doc-pane-close"
            onClick={onClosePane}
            title="收起整个文档区（恢复单列聊天）"
            aria-label="收起文档区"
          >
            <X size={16} strokeWidth={2} aria-hidden />
          </button>
        </div>
      </div>
      <div className="cowriter-doc-pane-stack" onContextMenu={handleDocStackContextMenu}>
        {ids.map((docId) => {
          // 懒挂载：未被切到过的文档先占位不挂载（不拉 snapshot/不开 websocket）
          if (docId !== activeDocId && !activatedDocIds.has(docId)) {
            return (
              <div
                key={docId}
                className="cowriter-doc-session-layer"
                role="tabpanel"
                aria-labelledby={`cowriter-tab-${docId}`}
                hidden
                aria-hidden="true"
              />
            );
          }
          return (
          <CowriterSingleDocSession
            key={docId}
            docId={docId}
            conversationId={conversationId}
            getAuthHeaders={getAuthHeaders}
            token={token}
            authenticated={authenticated}
            serverBaseUrl={serverBaseUrl}
            hidden={docId !== activeDocId}
            focusAnchorRequest={activeDocId === docId ? focusAnchorRequest : null}
            onFocusAnchorHandled={onFocusAnchorHandled}
            pendingSubdocTabId={
              pendingSubdocTab &&
              String(pendingSubdocTab.anchorId || '').trim() === String(docId).trim()
                ? String(pendingSubdocTab.subdocId || '').trim()
                : null
            }
            onConsumedPendingSubdocTab={onConsumePendingSubdocTab}
            onCowriterOpenDoc={onOpenDoc}
            chromeTextPreset={chromeTextPreset}
            paperViewModeTogglePlacement={paperViewModeTogglePlacement}
            paperHeaderSlotId={cowriterPaperHeaderSlotId}
            localDraftMarkdown={localDraftMarkdownByDocId[docId] ?? ''}
            collabUser={collabUser}
            onPickSelectionAsChatRef={onPickSelectionAsChatRef}
          />
          );
        })}
      </div>
      <FlowDocToast
        isOpen={flowdocToast.isOpen}
        message={flowdocToast.message}
        type={flowdocToast.type}
        onClose={dismissFlowdocToast}
      />
      {textPresetMenuPos ? (
        <div
          ref={textPresetMenuRef}
          className="cowriter-doc-text-preset-menu"
          role="menu"
          aria-label="文档字号"
          style={{ left: textPresetMenuPos.x, top: textPresetMenuPos.y }}
          onPointerDown={(ev) => ev.stopPropagation()}
        >
          <div className="cowriter-doc-text-preset-menu-heading">文档字号</div>
          {[
            { value: 'small', label: '更小' },
            { value: 'compact', label: '紧凑' },
            { value: 'default', label: '标准（与 FlowDoc 一致）' },
          ].map(({ value, label }) => (
            <button
              key={value}
              type="button"
              role="menuitemradio"
              aria-checked={chromeTextPreset === value}
              className={
                chromeTextPreset === value
                  ? 'cowriter-doc-text-preset-menu-item cowriter-doc-text-preset-menu-item--active'
                  : 'cowriter-doc-text-preset-menu-item'
              }
              onClick={() => {
                onChromeTextPresetChange?.(normalizeCowriterChromeTextPreset(value));
                setTextPresetMenuPos(null);
              }}
            >
              {label}
            </button>
          ))}
        </div>
      ) : null}
      {tabCtxMenu
        ? createPortal(
            <div
              ref={tabCtxMenuRef}
              className="webpage-header-subtab-dropdown cowriter-doc-tab-context-menu"
              style={{ top: tabCtxMenu.y, left: tabCtxMenu.x }}
              role="menu"
              aria-label="文档标签操作"
              onClick={(e) => e.stopPropagation()}
            >
              <button
                type="button"
                role="menuitem"
                className="webpage-header-subtab-dropdown__item"
                disabled={!FLOWDOC_ORIGIN}
                onClick={() => {
                  const did = tabCtxMenu.docId;
                  setTabCtxMenu(null);
                  if (!did || !FLOWDOC_ORIGIN) return;
                  window.open(`${FLOWDOC_ORIGIN}/${did}`, '_blank', 'noopener,noreferrer');
                }}
              >
                <svg
                  className="cowriter-doc-tab-context-menu__item-icon"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  aria-hidden
                >
                  <path d="M12 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-7" />
                  <path d="M8 13h5" />
                  <path d="M8 17h3" />
                  <path d="M16 8l6-6" />
                  <path d="M16 2h6v6" />
                </svg>
                <span>在 FlowDoc 里打开原文</span>
              </button>
              <button
                type="button"
                role="menuitem"
                className="webpage-header-subtab-dropdown__item"
                disabled={!FLOWDOC_ORIGIN}
                onClick={() => {
                  const did = tabCtxMenu.docId;
                  setTabCtxMenu(null);
                  if (!did || !FLOWDOC_ORIGIN) return;
                  const url = `${FLOWDOC_ORIGIN}/${did}`;
                  const ok = (msg) =>
                    setFlowdocToast({ isOpen: true, message: msg, type: 'success' });
                  const fail = () =>
                    setFlowdocToast({ isOpen: true, message: '复制失败', type: 'error' });
                  if (navigator.clipboard?.writeText) {
                    navigator.clipboard.writeText(url).then(
                      () => ok('已复制 FlowDoc 链接'),
                      fail,
                    );
                  } else {
                    fail();
                  }
                }}
              >
                <Link2 className="cowriter-doc-tab-context-menu__item-icon" size={14} strokeWidth={2} aria-hidden />
                <span>复制文档链接</span>
              </button>
              <button
                type="button"
                role="menuitem"
                className="webpage-header-subtab-dropdown__item"
                disabled={typeof onPickDocAsChatRef !== 'function'}
                onClick={() => {
                  const did = tabCtxMenu.docId;
                  const lbl = tabCtxMenu.label;
                  setTabCtxMenu(null);
                  if (!did || typeof onPickDocAsChatRef !== 'function') return;
                  onPickDocAsChatRef(did, { label: lbl });
                }}
              >
                <Quote className="cowriter-doc-tab-context-menu__item-icon" size={14} strokeWidth={2} aria-hidden />
                <span>引用全文到对话</span>
              </button>
            </div>,
            document.body,
          )
        : null}
    </aside>
  );
}

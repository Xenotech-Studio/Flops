import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { ListTree, X } from 'lucide-react';
import * as Y from 'yjs';
import RichEditor from '../flowdoc-editor-core/Editor.jsx';
import PaperEditor from '../flowdoc-editor-core/PaperEditor.jsx';
import DocumentBlockEditor from '../flowdoc-editor-core/DocumentBlockEditor.jsx';
import { FastapiWSProvider } from '../flowdoc-editor-core/SyncProvider.js';
import { DocTreeManager } from '../tree/DocTreeManager.js';
import { formatFlowDocCardHeaderTitle, useFlowDocItemTitle } from '../flops-chat-ui';
import CowriterFlowDocTreeSidebar from './CowriterFlowDocTreeSidebar.jsx';
import FlowDocToast from './FlowDocToast.jsx';
import { normalizeCowriterChromeTextPreset } from '../utils/cowriterEditorChromePreset.js';
import { isCowriterCreateDraftDocId } from '../utils/cowriterCreateDocDraft.js';

const FLOWDOC_ORIGIN =
  typeof import.meta !== 'undefined' && import.meta.env?.VITE_FLOWDOC_WEB_ORIGIN
    ? String(import.meta.env.VITE_FLOWDOC_WEB_ORIGIN).replace(/\/$/, '')
    : '';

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
function CowriterDocTabSegment({ docId, conversationId, isActive, onSelect, onCloseTab, allowClose, labelOverride }) {
  const resolvedName = useFlowDocItemTitle(docId, conversationId);
  const label = useMemo(() => {
    const o = typeof labelOverride === 'string' ? labelOverride.trim() : '';
    if (o) return o;
    return formatFlowDocCardHeaderTitle(resolvedName, docId) || docId || '—';
  }, [labelOverride, resolvedName, docId]);

  return (
    <div
      className={`cowriter-doc-tab-segment${isActive ? ' cowriter-doc-tab-segment--active' : ''}`}
      role="none"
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
function CowriterConnectedDocSession({
  docId,
  conversationId,
  getAuthHeaders,
  token,
  serverBaseUrl,
  hidden,
  focusAnchorRequest,
  onFocusAnchorHandled,
  chromeTextPreset,
  paperViewModeTogglePlacement = 'bottom',
  paperHeaderSlotId = 'flowdoc-paper-header-slot',
  /** 登录用户系统的用户 id，与 WebSocket access_token 一致（不再使用临时 u_*） */
  collabUser = null,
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

  const [docKind, setDocKind] = useState('loading');
  const [paperPdfUrl, setPaperPdfUrl] = useState('');
  const [paperMeta, setPaperMeta] = useState(null);
  const [docLoadError, setDocLoadError] = useState('');

  const authReady = typeof getAuthHeaders === 'function';
  const tokenOk = typeof token === 'string' && token.trim().length > 0;
  const missingTokenMsg = id && authReady && !tokenOk ? '未登录，无法建立文档协同连接' : '';

  const httpRoot = flowdocHttpApiRoot(serverBaseUrl);
  const wsServerUrl = flowdocWsServerUrl(serverBaseUrl);

  useEffect(() => {
    if (!id || !authReady || !tokenOk) {
      setDocKind('loading');
      setPaperMeta(null);
      setPaperPdfUrl('');
      setDocLoadError('');
      return undefined;
    }
    let cancelled = false;
    setDocKind('loading');
    setDocLoadError('');
    (async () => {
      try {
        const item = await treeManager.getItem(id);
        if (cancelled) return;
        const t = item?.type;
        if (t === 'paper') {
          const meta = item.meta && typeof item.meta === 'object' ? item.meta : {};
          setPaperPdfUrl(typeof meta.pdf_url === 'string' ? meta.pdf_url : '');
          setPaperMeta({ ...meta });
          setDocKind('paper');
        } else if (t === 'document') {
          setPaperMeta(null);
          setPaperPdfUrl('');
          setDocKind('rich');
        } else {
          setPaperMeta(null);
          setPaperPdfUrl('');
          setDocKind('unsupported');
        }
      } catch (e) {
        if (!cancelled) {
          setDocLoadError(e?.message || '加载文档信息失败');
          setDocKind('error');
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [id, treeManager, authReady, tokenOk]);

  // eslint-disable-next-line react-hooks/exhaustive-deps -- 按 docId 换新文档
  const ydoc = useMemo(() => new Y.Doc(), [id]);

  const [provider, setProvider] = useState(null);

  useEffect(() => {
    if (docKind !== 'rich' || !id || !authReady || !tokenOk || !httpRoot) return undefined;
    const ac = new AbortController();
    const cid = String(conversationId || '').trim();
    const q = cid ? `?conversation_id=${encodeURIComponent(cid)}` : '';
    (async () => {
      try {
        const res = await fetch(`${httpRoot}/doc/${encodeURIComponent(id)}/snapshot${q}`, {
          headers: getAuthHeaders(),
          signal: ac.signal,
        });
        if (!res.ok) return;
        const buf = new Uint8Array(await res.arrayBuffer());
        if (buf.byteLength > 0) {
          Y.applyUpdate(ydoc, buf);
        }
      } catch {
        /* 忽略 */
      }
    })();
    return () => ac.abort();
  }, [docKind, id, conversationId, ydoc, getAuthHeaders, authReady, tokenOk, httpRoot]);

  useEffect(() => {
    if (docKind !== 'rich' || !id || !authReady || !tokenOk || !wsServerUrl) {
      return undefined;
    }

    const cid = String(conversationId || '').trim();
    const snapshotSearch = cid ? `?conversation_id=${encodeURIComponent(cid)}` : '';

    const p = new FastapiWSProvider({
      serverUrl: wsServerUrl,
      docId: id,
      ydoc,
      debug: false,
      accessToken: token.trim(),
      snapshotSearch,
      getSnapshotHeaders: () => getAuthHeaders(),
      collabUser:
        collabUser && collabUser.id
          ? {
              id: String(collabUser.id),
              nickname: typeof collabUser.nickname === 'string' ? collabUser.nickname : '',
            }
          : null,
    });

    let cancelled = false;
    const t0 = window.setTimeout(() => {
      if (!cancelled) setProvider(p);
    }, 0);

    return () => {
      cancelled = true;
      window.clearTimeout(t0);
      try {
        p.destroy?.();
      } catch {
        /* ignore */
      }
      window.setTimeout(() => setProvider(null), 0);
    };
  }, [docKind, id, conversationId, ydoc, getAuthHeaders, token, authReady, tokenOk, wsServerUrl]);

  useEffect(() => {
    if (!provider || !collabUser?.id) return;
    provider.setUser({
      id: String(collabUser.id),
      nickname: typeof collabUser.nickname === 'string' ? collabUser.nickname : '',
    });
  }, [provider, collabUser?.id, collabUser?.nickname]);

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
            viewModeTogglePlacement={paperViewModeTogglePlacement}
            paperHeaderSlotId={paperHeaderSlotId}
          />
        </div>
      );
    } else if (docKind === 'rich') {
      body = (
        <div className="cowriter-doc-pane-body cowriter-doc-pane-body--rich cowriter-doc-session-body">
          {!provider ? (
            <div className="cowriter-doc-pane-placeholder" aria-busy="true">
              <p>正在连接协同编辑…</p>
            </div>
          ) : (
            <div className="cowriter-rich-editor-wrap">
              <RichEditor
                ydoc={ydoc}
                provider={provider}
                docId={id}
                treeManager={treeManager}
                focusAnchorRequest={focusAnchorRequest}
                onFocusAnchorHandled={onFocusAnchorHandled}
                editorPaneHidden={hidden}
                chromeTextPreset={chromeTextPreset}
                viewerUserId={collabUser?.id ? String(collabUser.id) : null}
              />
            </div>
          )}
        </div>
      );
    }
  }

  return (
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
        <div className="cowriter-doc-pane-footer">
          <a
            href={externalHref}
            target="_blank"
            rel="noopener noreferrer"
            className="cowriter-doc-pane-external-link"
          >
            在 FlowDoc 全屏打开
          </a>
        </div>
      ) : null}
    </div>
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
  serverBaseUrl = '',
  getAuthHeaders,
  token,
  onSelectDoc,
  onOpenDoc,
  onCloseDoc,
  onClosePane,
  focusAnchorRequest,
  onFocusAnchorHandled,
  chromeTextPreset,
  onChromeTextPresetChange,
  tabTitleOverrides = {},
  localDraftMarkdownByDocId = {},
  collabUser = null,
}) {
  const ids = useMemo(() => (Array.isArray(openDocIds) ? openDocIds : []), [openDocIds]);
  const cowriterPaperHeaderSlotId = useMemo(
    () => `cowriter-paper-header-${String(conversationId || '').replace(/[^a-zA-Z0-9_-]/g, '_')}`,
    [conversationId],
  );
  const paperViewModeTogglePlacement = ids.length === 1 ? 'header' : 'bottom';
  const tabsScrollRef = useRef(null);
  const tabsTrackRef = useRef(null);
  const [treeSidebarOpen, setTreeSidebarOpen] = useState(false);
  const [tabsScrollOverflowing, setTabsScrollOverflowing] = useState(false);
  const [flowdocToast, setFlowdocToast] = useState({ isOpen: false, message: '', type: 'info' });
  const [textPresetMenuPos, setTextPresetMenuPos] = useState(null);
  const textPresetMenuRef = useRef(null);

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
    if (e.target.closest('.cowriter-doc-pane-footer')) return;
    e.preventDefault();
    const { x, y } = clampCowriterTextPresetMenuPos(e.clientX, e.clientY);
    setTextPresetMenuPos({ x, y });
  }, []);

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
        baseUrl: treeBase,
      }),
    [getAuthHeaders, conversationId, treeBase],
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

  const docTabsTrack = (
    <div className="cowriter-doc-tabs-track" ref={tabsTrackRef}>
      <div className="cowriter-doc-catalog-in-track">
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
            />
          ))
        : null}
    </div>
  );

  return (
    <aside
      className={`cowriter-doc-pane${treeSidebarOpen ? ' cowriter-doc-pane--flowdoc-tree-open' : ''}`}
      aria-label="文档区"
    >
      <CowriterFlowDocTreeSidebar
        open={treeSidebarOpen}
        onClose={() => setTreeSidebarOpen(false)}
        treeManager={paneTreeManager}
        activeDocId={activeDocId}
        onOpenDocument={openDocFromTree}
      />
      <div className="cowriter-doc-floating-bar">
        {ids.length === 1 ? (
          <div className="cowriter-doc-paper-header-center" aria-hidden="true">
            <div id={cowriterPaperHeaderSlotId} className="flowdoc-paper-header-slot" />
          </div>
        ) : null}
        <div className="cowriter-doc-tabs" role="tablist" aria-label="已打开的文档">
          {tabsScrollOverflowing ? (
            <div className="cowriter-doc-tabs-scroll-shell">
              <div className="cowriter-doc-tabs-scroll cowriter-doc-tabs-scroll--overflowing" ref={tabsScrollRef}>
                {docTabsTrack}
              </div>
            </div>
          ) : (
            <div className="cowriter-doc-tabs-scroll" ref={tabsScrollRef}>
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
        {ids.map((docId) => (
          <CowriterSingleDocSession
            key={docId}
            docId={docId}
            conversationId={conversationId}
            getAuthHeaders={getAuthHeaders}
            token={token}
            serverBaseUrl={serverBaseUrl}
            hidden={docId !== activeDocId}
            focusAnchorRequest={
              focusAnchorRequest && focusAnchorRequest.docId === docId ? focusAnchorRequest : null
            }
            onFocusAnchorHandled={onFocusAnchorHandled}
            chromeTextPreset={chromeTextPreset}
            paperViewModeTogglePlacement={paperViewModeTogglePlacement}
            paperHeaderSlotId={cowriterPaperHeaderSlotId}
            localDraftMarkdown={localDraftMarkdownByDocId[docId] ?? ''}
            collabUser={collabUser}
          />
        ))}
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
    </aside>
  );
}

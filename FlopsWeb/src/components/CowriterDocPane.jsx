import { useEffect, useMemo, useRef, useState } from 'react';
import { X } from 'lucide-react';
import * as Y from 'yjs';
import RichEditor from '../flowdoc-editor-core/Editor.jsx';
import { FastapiWSProvider } from '../flowdoc-editor-core/SyncProvider.js';
import { DocTreeManager } from '../tree/DocTreeManager.js';
import { formatFlowDocCardHeaderTitle, useFlowDocItemTitle } from '../flops-chat-ui';

const FLOWDOC_ORIGIN =
  typeof import.meta !== 'undefined' && import.meta.env?.VITE_FLOWDOC_WEB_ORIGIN
    ? String(import.meta.env.VITE_FLOWDOC_WEB_ORIGIN).replace(/\/$/, '')
    : '';

/** 与 FlowTask ProjectViewToggle 一致：灰色轨道 + 选中项白色浮片；多文档时可关单页 */
function CowriterDocTabSegment({
  docId,
  conversationId,
  isActive,
  onSelect,
  onCloseTab,
  allowClose,
}) {
  const resolvedName = useFlowDocItemTitle(docId, conversationId);
  const label = useMemo(
    () => formatFlowDocCardHeaderTitle(resolvedName, docId) || docId || '—',
    [resolvedName, docId],
  );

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

/**
 * 单个文档：Yjs + WS + RichEditor；隐藏时仍挂载以保持协同连接。
 */
function CowriterSingleDocSession({
  docId,
  conversationId,
  getAuthHeaders,
  token,
  hidden,
}) {
  const id = typeof docId === 'string' ? docId.trim() : '';

  const treeManager = useMemo(
    () =>
      new DocTreeManager({
        getAuthHeaders,
        getConversationId: () => String(conversationId || '').trim(),
      }),
    [getAuthHeaders, conversationId],
  );

  // eslint-disable-next-line react-hooks/exhaustive-deps -- 按 docId 换新文档
  const ydoc = useMemo(() => new Y.Doc(), [id]);

  const [provider, setProvider] = useState(null);

  const authReady = typeof getAuthHeaders === 'function';
  const tokenOk = typeof token === 'string' && token.trim().length > 0;
  const missingTokenMsg =
    id && authReady && !tokenOk ? '未登录，无法建立文档协同连接' : '';

  useEffect(() => {
    if (!id || !authReady || !tokenOk) return undefined;
    const ac = new AbortController();
    const cid = String(conversationId || '').trim();
    const q = cid ? `?conversation_id=${encodeURIComponent(cid)}` : '';
    (async () => {
      try {
        const res = await fetch(`/api/flowdoc/doc/${encodeURIComponent(id)}/snapshot${q}`, {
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
  }, [id, conversationId, ydoc, getAuthHeaders, authReady, tokenOk]);

  useEffect(() => {
    if (!id || !authReady || !tokenOk) {
      return undefined;
    }

    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const host = window.location.host;
    const serverUrl = `${protocol}//${host}/api/flowdoc`;
    const cid = String(conversationId || '').trim();
    const snapshotSearch = cid ? `?conversation_id=${encodeURIComponent(cid)}` : '';

    const p = new FastapiWSProvider({
      serverUrl,
      docId: id,
      ydoc,
      debug: false,
      accessToken: token.trim(),
      snapshotSearch,
      getSnapshotHeaders: () => getAuthHeaders(),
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
  }, [id, conversationId, ydoc, getAuthHeaders, token, authReady, tokenOk]);

  const externalHref = FLOWDOC_ORIGIN && id ? `${FLOWDOC_ORIGIN}/${id}` : '';

  if (!id) return null;

  return (
    <div
      className="cowriter-doc-session-layer"
      role="tabpanel"
      aria-labelledby={`cowriter-tab-${id}`}
      hidden={hidden}
    >
      <div className="cowriter-doc-pane-body cowriter-doc-pane-body--rich cowriter-doc-session-body">
        {missingTokenMsg ? (
          <div className="cowriter-doc-pane-placeholder cowriter-doc-pane-error">
            <p>{missingTokenMsg}</p>
          </div>
        ) : null}
        {!missingTokenMsg && !provider ? (
          <div className="cowriter-doc-pane-placeholder" aria-busy="true">
            <p>正在连接协同编辑…</p>
          </div>
        ) : null}
        {!missingTokenMsg && provider ? (
          <div className="cowriter-rich-editor-wrap">
            <RichEditor ydoc={ydoc} provider={provider} docId={id} treeManager={treeManager} />
          </div>
        ) : null}
      </div>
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

/**
 * Cowriter 左侧：支持多文档标签；顶栏（标签 + 关闭）悬浮在正文之上。
 */
export default function CowriterDocPane({
  openDocIds,
  activeDocId,
  conversationId,
  getAuthHeaders,
  token,
  onSelectDoc,
  onCloseDoc,
  onClosePane,
}) {
  const ids = Array.isArray(openDocIds) ? openDocIds : [];
  const tabsScrollRef = useRef(null);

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
  }, [ids.length]);

  return (
    <aside className="cowriter-doc-pane" aria-label="文档区">
      <div className="cowriter-doc-floating-bar">
        {ids.length > 1 ? (
          <div className="cowriter-doc-tabs" role="tablist" aria-label="已打开的文档">
            <div className="cowriter-doc-tabs-scroll" ref={tabsScrollRef}>
              <div className="cowriter-doc-tabs-track">
                {ids.map((docId) => (
                  <CowriterDocTabSegment
                    key={docId}
                    docId={docId}
                    conversationId={conversationId}
                    isActive={docId === activeDocId}
                    onSelect={onSelectDoc}
                    onCloseTab={onCloseDoc}
                    allowClose
                  />
                ))}
              </div>
            </div>
          </div>
        ) : null}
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
      <div className="cowriter-doc-pane-stack">
        {ids.map((docId) => (
          <CowriterSingleDocSession
            key={docId}
            docId={docId}
            conversationId={conversationId}
            getAuthHeaders={getAuthHeaders}
            token={token}
            hidden={docId !== activeDocId}
          />
        ))}
      </div>
    </aside>
  );
}

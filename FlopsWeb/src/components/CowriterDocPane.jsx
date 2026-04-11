import { useEffect, useMemo, useState } from 'react';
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

/**
 * Cowriter 左侧：Yjs + WebSocket（经 Flops /api/flowdoc）+ FlowDoc 同源 RichEditor，满血协同编辑。
 */
export default function CowriterDocPane({
  docId,
  conversationId,
  getAuthHeaders,
  token,
  onClose,
}) {
  const id = typeof docId === 'string' ? docId.trim() : '';
  const resolvedName = useFlowDocItemTitle(id, conversationId);
  const headerLine = useMemo(() => formatFlowDocCardHeaderTitle(resolvedName, id), [resolvedName, id]);

  const treeManager = useMemo(
    () =>
      new DocTreeManager({
        getAuthHeaders,
        getConversationId: () => String(conversationId || '').trim(),
      }),
    [getAuthHeaders, conversationId],
  );

  // id 仅用于依赖：切换文档时必须换新的 Y.Doc（回调体未直接引用 id）
  // eslint-disable-next-line react-hooks/exhaustive-deps -- 按 docId 换新文档
  const ydoc = useMemo(() => new Y.Doc(), [id]);

  const [provider, setProvider] = useState(null);

  const authReady = typeof getAuthHeaders === 'function';
  const tokenOk = typeof token === 'string' && token.trim().length > 0;
  const missingTokenMsg =
    id && authReady && !tokenOk ? '未登录，无法建立文档协同连接' : '';

  /** HTTP 快照灌入 Y.Doc：WS 若反复断连仍可先看到正文；与 FlowDoc 连接后下发的快照可安全合并（Yjs CRDT）。 */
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
        /* 忽略：无快照或网络错误时仍依赖 WS */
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

  return (
    <aside className="cowriter-doc-pane" aria-label="文档区">
      <div className="cowriter-doc-pane-toolbar">
        <div className="cowriter-doc-pane-title-block">
          <span className="cowriter-doc-pane-label">文档</span>
          <span className="cowriter-doc-pane-title" title={headerLine || id || ''}>
            {headerLine || id || '—'}
          </span>
        </div>
        <button
          type="button"
          className="cowriter-doc-pane-close"
          onClick={onClose}
          title="收起文档区（恢复单列聊天）"
          aria-label="收起文档区"
        >
          <X size={18} strokeWidth={2} aria-hidden />
        </button>
      </div>
      <div className="cowriter-doc-pane-body cowriter-doc-pane-body--rich">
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
    </aside>
  );
}

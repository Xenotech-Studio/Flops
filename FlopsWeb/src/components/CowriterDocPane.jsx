import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ListTree, X } from 'lucide-react';
import * as Y from 'yjs';
import RichEditor from '../flowdoc-editor-core/Editor.jsx';
import PaperEditor from '../flowdoc-editor-core/PaperEditor.jsx';
import WebPageEditor from '../flowdoc-editor-core/WebPageEditor.jsx';
import DocumentBlockEditor from '../flowdoc-editor-core/DocumentBlockEditor.jsx';
import { FastapiWSProvider } from '../flowdoc-editor-core/SyncProvider.js';
import { DocTreeManager } from '../tree/DocTreeManager.js';
import { useFlowDocItemTitle } from '../flops-chat-ui';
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
    : '';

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
function CowriterDocTabSegment({ docId, conversationId, isActive, onSelect, onCloseTab, allowClose, labelOverride }) {
  const resolvedName = useFlowDocItemTitle(docId, conversationId);
  const label = useMemo(() => {
    const o = typeof labelOverride === 'string' ? labelOverride.trim() : '';
    if (o) return o;
    const trimmed = resolvedName && String(resolvedName).trim() ? String(resolvedName).trim() : '';
    return trimmed || docId || '—';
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
    return seedSnapshot.type === 'paper' ? 'paper' : 'rich';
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
  const [paperSubdocProvider, setPaperSubdocProvider] = useState(null);
  const [subdocTabMenuOpenId, setSubdocTabMenuOpenId] = useState(null);
  const [subdocTabMenuPlacement, setSubdocTabMenuPlacement] = useState(null);
  const subdocTabMenuDropdownRef = useRef(null);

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
        } else if (t === 'document') {
          const nm = item?.name;
          const nextTitle = nm != null && String(nm).trim() ? String(nm).trim() : null;
          setRichDocTreeTitle((prev) => (prev === nextTitle ? prev : nextTitle));
          setPaperMeta(null);
          setPaperPdfUrl('');
          setAnchorSubdocs((prev) => (prev.length === 0 ? prev : []));
          setPaperHostTitle(null);
          setDocKind((prev) => (prev === 'rich' ? prev : 'rich'));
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
  }, [id, treeManager, authReady, tokenOk, seedSnapshot]);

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
        const parent = await treeManager.getItem(id);
        const meta = { ...(parent.meta || {}) };
        const subs = normalizeSubdocRefs(meta).filter((x) => x.id !== subdocId);
        meta.subdocs = subs;
        await treeManager.updateItem(id, { meta });
        await treeManager.deleteItem(subdocId);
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
    if (!paperSubdocYjsId || !authReady || !tokenOk || !httpRoot) return undefined;
    const ac = new AbortController();
    const cid = String(conversationId || '').trim();
    const q = cid ? `?conversation_id=${encodeURIComponent(cid)}` : '';
    (async () => {
      try {
        const res = await fetch(`${httpRoot}/doc/${encodeURIComponent(paperSubdocYjsId)}/snapshot${q}`, {
          headers: getAuthHeaders(),
          signal: ac.signal,
        });
        if (!res.ok) return;
        const buf = new Uint8Array(await res.arrayBuffer());
        if (buf.byteLength > 0) {
          Y.applyUpdate(paperSubdocYdoc, buf);
        }
      } catch {
        /* ignore */
      }
    })();
    return () => ac.abort();
  }, [paperSubdocYjsId, paperSubdocYdoc, conversationId, getAuthHeaders, authReady, tokenOk, httpRoot]);

  useEffect(() => {
    if (!paperSubdocYjsId || !authReady || !tokenOk || !wsServerUrl) {
      return undefined;
    }

    const cid = String(conversationId || '').trim();
    const snapshotSearch = cid ? `?conversation_id=${encodeURIComponent(cid)}` : '';

    const p = new FastapiWSProvider({
      serverUrl: wsServerUrl,
      docId: paperSubdocYjsId,
      ydoc: paperSubdocYdoc,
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
      if (!cancelled) setPaperSubdocProvider(p);
    }, 0);

    return () => {
      cancelled = true;
      window.clearTimeout(t0);
      try {
        p.destroy?.();
      } catch {
        /* ignore */
      }
      window.setTimeout(() => setPaperSubdocProvider(null), 0);
    };
  }, [paperSubdocYjsId, paperSubdocYdoc, conversationId, getAuthHeaders, token, authReady, tokenOk, wsServerUrl, collabUser?.id, collabUser?.nickname]);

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
                hostTitle: paperHostTitle || '',
              })
          : null;
      return (
        <RichEditor
          ydoc={paperSubdocYjsData.ydoc}
          provider={paperSubdocYjsData.provider}
          docId={paperSubdocEffectiveId}
          initialDocTitle={subdocTitleHint || undefined}
          focusAnchorRequest={paperEmbedRichFocusRequest}
          onFocusAnchorHandled={onFocusAnchorHandled}
          chromeTextPreset={chromeTextPreset}
          viewerUserId={collabUser?.id ? String(collabUser.id) : null}
          onPickSelectionAsChatRef={wrappedPickSelectionForEmbed}
        />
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
            viewModeTogglePlacement={paperViewModeTogglePlacement}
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
                initialDocTitle={richDocTreeTitle != null ? richDocTreeTitle : undefined}
                focusAnchorRequest={richFocusAnchorRequest}
                onFocusAnchorHandled={onFocusAnchorHandled}
                editorPaneHidden={hidden}
                chromeTextPreset={chromeTextPreset}
                viewerUserId={collabUser?.id ? String(collabUser.id) : null}
                onPickSelectionAsChatRef={onPickSelectionAsChatRef}
              />
            </div>
          )}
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
  serverBaseUrl = '',
  getAuthHeaders,
  token,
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
  /** 选区→聊天引用：可选回调；签名 ({ docId, title, selectionMd }) => void */
  onPickSelectionAsChatRef = null,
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
      {!hideInlineTreeUI ? (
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
            />
          ))
        : null}
    </div>
  );

  return (
    <aside
      className={`cowriter-doc-pane${
        !hideInlineTreeUI && treeSidebarOpen ? ' cowriter-doc-pane--flowdoc-tree-open' : ''
      }`}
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
        />
      ) : null}
      <div className="cowriter-doc-floating-bar">
        {ids.length === 1 ? (
          <div className="cowriter-doc-paper-header-center" aria-hidden="true">
            <div id={cowriterPaperHeaderSlotId} className="flowdoc-paper-header-slot" />
          </div>
        ) : null}
        <div className="cowriter-doc-tabs" role="tablist" aria-label="已打开的文档">
          {tabsScrollOverflowing ? (
            <div className="cowriter-doc-tabs-scroll-shell">
              <div
                className="cowriter-doc-tabs-scroll cowriter-doc-tabs-scroll--overflowing"
                ref={tabsScrollRef}
                style={{ '--tab-count': ids.length }}
              >
                {docTabsTrack}
              </div>
            </div>
          ) : (
            <div
              className="cowriter-doc-tabs-scroll"
              ref={tabsScrollRef}
              style={{ '--tab-count': ids.length }}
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
        {ids.map((docId) => (
          <CowriterSingleDocSession
            key={docId}
            docId={docId}
            conversationId={conversationId}
            getAuthHeaders={getAuthHeaders}
            token={token}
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

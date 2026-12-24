import TreeDeleteDialog from "./TreeDeleteDialog.jsx";
import { createPortal } from "react-dom";
import { useTreeSelection } from "./useTreeSelection.js";
import TreeSelectionActions from "./TreeSelectionActions.jsx";
import "./treeSelection.css";
import { useTreeReveal } from "./useTreeReveal.js";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronRight, Folder, Inbox, Link2, Search, X } from "lucide-react";
import {
  FileText as FlowDocFileTextIcon,
  FileTextWithChildren,
  FileTextWithChildrenOpened,
} from "../icons/Icons.jsx";
import {
  CURRENT_SESSION_DRAFTS_FOLDER_TITLE,
  FLOPS_DRAFTS_SECTION_TITLE,
  ancestorFolderIdsToReveal,
  buildFlowDocTreeIndex,
  buildSubtreeContainsOpenDocLookup,
  computeFilterSets,
  getVisibleChildren,
  idEq,
  itemLabel,
  partitionFlowDocDrafts,
  shouldShowOpenDotMarker,
  stripDraftNodesFromCachedFlat,
  treeNodeHasChildren,
} from "./cowriterFlowDocTreeModel.js";
import CurrentSessionDraftsHelpHint from "./CurrentSessionDraftsHelpHint.jsx";

/** Cowriter 树节点可在侧边栏点击打开的文档类型（与 FlowDoc tree item 一致）。 */
function isOpenableDocType(type) {
  return (
    type === "document" ||
    type === "paper" ||
    type === "transcription" ||
    type === "webpage" ||
    type === "flowbase"
  );
}

const COOPERATE_INBOX_FOLDER_ID = "__flowdoc_coop_inbox__";

function isCooperateInboxNode(nodeType, nodeId) {
  return nodeType === "cooperateInbox" || idEq(nodeId, COOPERATE_INBOX_FOLDER_ID);
}

function FlowDocTreeDocGlyph({ nodeType, nodeId, hasKids, branchOpen }) {
  if (isCooperateInboxNode(nodeType, nodeId)) {
    return <Inbox size={14} strokeWidth={2} />;
  }
  if (nodeType === "folder") {
    return <Folder size={14} strokeWidth={2} />;
  }
  if (hasKids && branchOpen) {
    return <FileTextWithChildrenOpened size={14} />;
  }
  if (hasKids) {
    return <FileTextWithChildren size={14} />;
  }
  return <FlowDocFileTextIcon size={14} />;
}

function FlowDocTreeRows({
  treeIndex,
  parentId,
  depth,
  expanded,
  toggle,
  activeDocId,
  openDocIdSet,
  subtreeContainsOpenDoc,
  onOpenDocument,
  onPickDocument,
  selection,
  onRowContextMenu,
  visibleIds,
  excludeIds = null,
  readOnlyNodeIds = null,
}) {
  const children = useMemo(
    () => getVisibleChildren(treeIndex, parentId, visibleIds, excludeIds),
    [treeIndex, parentId, visibleIds, excludeIds],
  );

  return (
    <>
      {children.map((node) => {
        const isOpenableDoc = isOpenableDocType(node.type);
        const open = expanded.has(String(node.id));
        const hasKids = treeNodeHasChildren(treeIndex, node.id, excludeIds);
        const label = itemLabel(node);
        const active = isOpenableDoc && idEq(node.id, activeDocId);
        const isOpenTab = isOpenableDoc && openDocIdSet.has(String(node.id));
        const dotEligible = shouldShowOpenDotMarker(treeIndex, node, expanded, subtreeContainsOpenDoc);
        const showOpenCheck = isOpenTab || active;
        const showOpenDotMarker = dotEligible && !showOpenCheck;
        const isReadOnlyDraft = Boolean(readOnlyNodeIds && readOnlyNodeIds.has(String(node.id)));

        return (
          <React.Fragment key={node.id}>
            <div
              onContextMenu={(event) => onRowContextMenu(event, node.id)}
              data-fdt-id={String(node.id)}
              data-draft-readonly={isReadOnlyDraft ? "true" : undefined}
              data-selected={selection.selected.has(String(node.id)) ? "true" : "false"}
              onMouseDown={(e) => { if (e.shiftKey || e.metaKey || e.ctrlKey) e.preventDefault(); }}
              onClick={(e) => {
                if (e.target.closest("input, .cowriter-flowdoc-tree-chevron, .cowriter-flowdoc-tree-row-more")) return;
                if (!selection.selectRow(e, node.id) || !isOpenableDoc) return;
                if (onPickDocument) onPickDocument(String(node.id), { label, docType: node.type });
                else onOpenDocument?.(node.id, e, { preview: true });
              }}
              className={`cowriter-flowdoc-tree-row${active ? " cowriter-flowdoc-tree-row--active" : ""}${
                isOpenTab ? " cowriter-flowdoc-tree-row--open-tab" : ""
              }${showOpenDotMarker ? " cowriter-flowdoc-tree-row--open-path" : ""}`}
              style={{ paddingLeft: `${10 + depth * 14}px` }}
            >
              {hasKids ? (
                <button
                  type="button"
                  className={`cowriter-flowdoc-tree-chevron${open ? " cowriter-flowdoc-tree-chevron--open" : ""}`}
                  aria-label={open ? "折叠" : "展开"}
                  aria-expanded={open}
                  onClick={() => toggle(node.id)}
                >
                  <ChevronRight className="cowriter-flowdoc-tree-chevron-icon" size={14} strokeWidth={2} aria-hidden />
                </button>
              ) : (
                <span className="cowriter-flowdoc-tree-chevron-spacer" aria-hidden />
              )}
              <span className="cowriter-flowdoc-tree-icon" aria-hidden>
                <FlowDocTreeDocGlyph nodeType={node.type} nodeId={node.id} hasKids={hasKids} branchOpen={open} />
              </span>
              <div className="cowriter-flowdoc-tree-label-with-marker">
                {isOpenableDoc ? (
                  <button
                    type="button"
                    className="cowriter-flowdoc-tree-label-btn"
                    title={label}
                  >
                    {label}
                  </button>
                ) : (
                  <span className="cowriter-flowdoc-tree-label">{label}</span>
                )}
                {showOpenDotMarker ? (
                  <span className="cowriter-flowdoc-tree-open-marker" aria-hidden>
                    ·
                  </span>
                ) : showOpenCheck ? (
                  <span className="cowriter-flowdoc-tree-active-check" aria-label="已打开" title="已打开">
                    <Check className="cowriter-flowdoc-tree-active-check-icon" size={11} strokeWidth={2} aria-hidden />
                  </span>
                ) : null}
              </div>
            </div>
            {hasKids && open ? (
              <FlowDocTreeRows
                treeIndex={treeIndex}
                parentId={node.id}
                depth={depth + 1}
                expanded={expanded}
                toggle={toggle}
                activeDocId={activeDocId}
                openDocIdSet={openDocIdSet}
                subtreeContainsOpenDoc={subtreeContainsOpenDoc}
                onOpenDocument={onOpenDocument}
                selection={selection}
                onRowContextMenu={onRowContextMenu}
                onPickDocument={onPickDocument}
                visibleIds={visibleIds}
                excludeIds={excludeIds}
                readOnlyNodeIds={readOnlyNodeIds}
              />
            ) : null}
          </React.Fragment>
        );
      })}
    </>
  );
}

/**
 * FlowDoc 文档树（与 DocTreeManager / tx API 一致）。drawer：侧滑；dialog：居中模态（如输入区选文）。
 * @param {'drawer'|'dialog'} [props.presentation]
 * @param {(docId: string, detail: { label: string }) => void} [props.onPickDocument] 若提供，点击文档走选取而非 onOpenDocument
 */
export default function CowriterFlowDocTreeSidebar({
  open,
  onClose,
  treeManager,
  activeDocId,
  openDocIds = [],
  onOpenDocument,
  onPickDocument,
  presentation = "drawer",
  panelId,
  pickPanelTitle,
  // wide-tree 外置目录列的 header 用它渲染模式切换器（替代标题文本，对齐 Desktop）；drawer 态不传=显标题。
  headerSlot = null,
  autoRevealActive = true,
  revealTarget = null,
  onRevealed = null,
  // 草稿区视角：聊天内侧栏传 "session"（空时整段隐藏，仅显示本对话可访问草稿）；Docs 全量模式传 "all"（常驻且默认折叠）。
  draftsSectionMode = "session",
  currentConversationId = "",
  conversationTitleById = null,
  getAuthHeaders = null,
  agentDisplayName = "",
}) {
  const [flat, setFlat] = useState([]);
  const [rootId, setRootId] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [expanded, setExpanded] = useState(() => new Set());
  const treeListRef = useRef(null);
  const flatRef = useRef(flat);
  useEffect(() => { flatRef.current = flat; }, [flat]);
  const rootIdRef = useRef(rootId);
  useEffect(() => { rootIdRef.current = rootId; }, [rootId]);
  const reqSeqRef = useRef(0);
  const sessionScopeKey = `${draftsSectionMode}::${
    draftsSectionMode === "session" ? String(currentConversationId || "").trim() : "all"
  }`;
  const lastScopeKeyRef = useRef(sessionScopeKey);

  // 切换对话或视角时立刻清理旧会话的草稿节点并递增请求序号，防止上一会话草稿闪现或乱序覆盖。
  useEffect(() => {
    if (lastScopeKeyRef.current === sessionScopeKey) return;
    lastScopeKeyRef.current = sessionScopeKey;
    reqSeqRef.current += 1;
    setError(null);
    setSelectionMenu(null);
    if (draftsSectionMode === "session") {
      setFlat((prev) => {
        const cleaned = stripDraftNodesFromCachedFlat(prev, rootIdRef.current);
        flatRef.current = cleaned;
        return cleaned;
      });
    }
  }, [sessionScopeKey, draftsSectionMode]);
  const [query, setQuery] = useState("");
  const searchInputRef = useRef(null);
  useEffect(() => {
    if (open && presentation === "dialog") searchInputRef.current?.focus();
  }, [open, presentation]);
  const [pasteOpen, setPasteOpen] = useState(false);
  const [pasteValue, setPasteValue] = useState("");
  const [pasteError, setPasteError] = useState(null);
  const [pasteBusy, setPasteBusy] = useState(false);

  const openPasteDialog = useCallback(() => {
    setPasteOpen(true);
    setPasteError(null);
  }, []);
  const closePasteDialog = useCallback(() => {
    setPasteOpen(false);
    setPasteValue("");
    setPasteError(null);
    setPasteBusy(false);
  }, []);

  const handlePasteShareLink = useCallback(async () => {
    const raw = String(pasteValue || "").trim();
    if (!raw) return;
    setPasteBusy(true);
    setPasteError(null);
    try {
      let docId = raw;
      try {
        const u = new URL(raw, window.location.origin);
        const seg = u.pathname.split("/").filter(Boolean).pop();
        if (seg) docId = seg;
      } catch {
        // 不是 URL：把 raw 当作裸 doc_id 用
      }
      docId = docId.replace(/[^0-9a-fA-F-]/g, "");
      if (!docId) {
        setPasteError("链接里没识别到 doc id");
        return;
      }
      const { item, accessRole } = await treeManager.getItemWithAccess(docId);
      if (!item) {
        setPasteError("找不到文档，或未公开分享");
        return;
      }
      const anchorId = item.meta?.subdocOf ? String(item.meta.subdocOf).trim() : "";
      const targetId = anchorId && anchorId !== item.id ? anchorId : item.id;
      let label = item.name;
      if (targetId !== item.id) {
        try {
          const anchor = await treeManager.getItem(targetId);
          if (anchor?.name) label = anchor.name;
        } catch {}
      }
      onPickDocument?.(targetId, { label: label || "FlowDoc", accessRole });
      setPasteValue("");
      setPasteOpen(false);
    } catch (e) {
      setPasteError(e?.message || "无法解析链接");
    } finally {
      setPasteBusy(false);
    }
  }, [pasteValue, treeManager, onPickDocument]);

  const load = useCallback(async () => {
    if (!treeManager) return;
    const mySeq = ++reqSeqRef.current;
    if (!flatRef.current.length) setLoading(true);
    setError(null);
    try {
      const root = await treeManager.getRootFolder();
      const tree = await treeManager.getTree();
      if (mySeq !== reqSeqRef.current) return;
      setRootId(root?.id ?? null);
      setFlat(Array.isArray(tree) ? tree : []);
      setExpanded((prev) => {
        if (root?.id == null || prev.has(String(root.id))) return prev;
        return new Set(prev).add(String(root.id));
      });
    } catch (e) {
      if (mySeq !== reqSeqRef.current) return;
      // 聊天模式下加载失败绝不保留旧草稿节点（防止撤权/切会话后旧草稿残留），仅保留非草稿主目录或显示错误
      if (draftsSectionMode === "session") {
        const cleaned = stripDraftNodesFromCachedFlat(flatRef.current, rootIdRef.current);
        flatRef.current = cleaned;
        setFlat(cleaned);
        if (!cleaned.length) {
          setRootId(null);
          setError(e?.message || "加载文档树失败");
        }
      } else if (!flatRef.current.length) {
        setFlat([]);
        setRootId(null);
        setError(e?.message || "加载文档树失败");
      }
    } finally {
      if (mySeq === reqSeqRef.current) setLoading(false);
    }
  }, [treeManager, draftsSectionMode]);

  const normalizedOpenDocIds = useMemo(() => {
    if (!Array.isArray(openDocIds)) return [];
    return [...new Set(openDocIds.filter((id) => id != null && id !== "").map(String))];
  }, [openDocIds]);

  const openDocIdsFingerprint = useMemo(() => [...normalizedOpenDocIds].sort().join("\u001e"), [normalizedOpenDocIds]);

  const treeIndex = useMemo(() => buildFlowDocTreeIndex(flat), [flat]);

  const draftPartition = useMemo(
    () =>
      partitionFlowDocDrafts(treeIndex, rootId, {
        mode: draftsSectionMode,
        currentConversationId,
        conversationTitleById,
      }),
    [treeIndex, rootId, draftsSectionMode, currentConversationId, conversationTitleById],
  );

  // Docs 全量视角默认折叠；聊天内侧栏单层「本对话草稿区」有内容时默认展开（用户可手动折叠/展开）。
  const [draftsSectionOpen, setDraftsSectionOpen] = useState(() => draftsSectionMode !== "all");
  const [currentDraftsOpen, setCurrentDraftsOpen] = useState(true);
  const [collapsedDraftGroups, setCollapsedDraftGroups] = useState(() => new Set());
  useEffect(() => {
    setDraftsSectionOpen(draftsSectionMode !== "all");
    if (draftsSectionMode === "session") setCurrentDraftsOpen(true);
  }, [draftsSectionMode]);

  const toggleDraftGroup = useCallback((sessionId) => {
    setCollapsedDraftGroups((prev) => {
      const next = new Set(prev);
      if (next.has(sessionId)) next.delete(sessionId);
      else next.add(sessionId);
      return next;
    });
  }, []);

  const [revokingDraftSid, setRevokingDraftSid] = useState("");
  const handleRevokeDraftVisibility = useCallback(
    async (e, targetSessionId) => {
      e.stopPropagation();
      e.preventDefault();
      const cid = String(currentConversationId || "").trim();
      const tid = String(targetSessionId || "").trim();
      if (!cid || !tid || cid === tid || typeof getAuthHeaders !== "function") return;
      setRevokingDraftSid(tid);
      try {
        const res = await fetch(
          `/api/conversations/${encodeURIComponent(cid)}/draft-visibility/${encodeURIComponent(tid)}`,
          {
            method: "DELETE",
            headers: { ...(getAuthHeaders() || {}) },
          },
        );
        if (res.ok) {
          void load();
          try {
            window.dispatchEvent(new CustomEvent("flowdocDocTreeChanged"));
          } catch { /* noop */ }
        }
      } catch {
        // 静默忽略网络抖动，不改变对话内容授权
      } finally {
        setRevokingDraftSid("");
      }
    },
    [currentConversationId, getAuthHeaders, load],
  );

  /** 搜索：实时按节点名称过滤树；匹配命中后保留祖先路径，自动展开。 */
  const filterSets = useMemo(
    () => computeFilterSets(treeIndex, flat, rootId, query, draftPartition),
    [treeIndex, flat, rootId, query, draftPartition],
  );

  const visibleDraftGroups = useMemo(() => {
    if (!draftPartition.groups.length) return [];
    if (!filterSets) return draftPartition.groups;
    return draftPartition.groups.filter((g) => {
      if (filterSets.matchedDraftGroups?.has(g.sessionId)) return true;
      return g.folderIds.some((fid) =>
        getVisibleChildren(treeIndex, fid, filterSets.visible).length > 0,
      );
    });
  }, [draftPartition.groups, filterSets, treeIndex]);

  const visibleCurrentDraftGroup = useMemo(
    () => (draftPartition.mode === "session" ? visibleDraftGroups.find((g) => g.isCurrent) || null : null),
    [draftPartition.mode, visibleDraftGroups],
  );

  const visibleSharedDraftGroups = useMemo(
    () => (draftPartition.mode === "session" ? visibleDraftGroups.filter((g) => !g.isCurrent) : []),
    [draftPartition.mode, visibleDraftGroups],
  );

  useEffect(() => {
    if (!filterSets) return;
    setExpanded((prev) => {
      const next = new Set([...prev].map((x) => String(x)));
      for (const id of filterSets.visible) next.add(id);
      return next;
    });
    if (visibleDraftGroups.length > 0) {
      setDraftsSectionOpen(true);
      if (visibleCurrentDraftGroup) setCurrentDraftsOpen(true);
    }
  }, [filterSets, visibleDraftGroups.length, visibleCurrentDraftGroup]);

  useEffect(() => {
    if (!activeDocId) return;
    const aid = String(activeDocId);
    if (!draftPartition.draftNodeIds.has(aid)) return;
    setDraftsSectionOpen(true);
    if (draftPartition.mode === "session") {
      if (draftPartition.currentGroup) {
        const ancestors = ancestorFolderIdsToReveal(treeIndex, rootId, aid).map(String);
        const inCurrent = draftPartition.currentGroup.folderIds.some(
          (fid) => fid === aid || ancestors.includes(fid),
        );
        if (inCurrent) setCurrentDraftsOpen(true);
      }
      if (draftPartition.otherGroups?.length) {
        const ancestors = ancestorFolderIdsToReveal(treeIndex, rootId, aid).map(String);
        for (const g of draftPartition.otherGroups) {
          if (g.folderIds.some((fid) => fid === aid || ancestors.includes(fid))) {
            setCollapsedDraftGroups((prev) => {
              if (!prev.has(g.sessionId)) return prev;
              const next = new Set(prev);
              next.delete(g.sessionId);
              return next;
            });
          }
        }
      }
    }
  }, [activeDocId, draftPartition, treeIndex, rootId]);

  /** 侧边栏打开时：初次加载；已打开标签集合或当前会话变化时重新拉树 */
  useEffect(() => {
    if (!open) return;
    void load();
  }, [open, load, openDocIdsFingerprint, sessionScopeKey]);

  /** 关闭时复位搜索/弹窗状态 */
  useEffect(() => {
    if (open) return;
    setQuery("");
    setPasteOpen(false);
    setPasteValue("");
    setPasteError(null);
    setPasteBusy(false);
  }, [open]);

  useEffect(() => {
    if (!open) return undefined;
    const onTreeChanged = () => {
      void load();
    };
    window.addEventListener("flowdocDocTreeChanged", onTreeChanged);
    return () => window.removeEventListener("flowdocDocTreeChanged", onTreeChanged);
  }, [open, load]);

  const resolveAncestors = useCallback(
    (_flat, rId, docId) => ancestorFolderIdsToReveal(treeIndex, rId, docId),
    [treeIndex],
  );

  const { cancelReveal } = useTreeReveal({
    open, activeDocId, autoRevealActive, revealTarget, onRevealed,
    scope: treeManager, flat, rootId, expanded, setExpanded, treeListRef,
    ancestorFolderIdsToReveal: resolveAncestors, visibilityKey: query,
  });

  const selection = useTreeSelection({ flat, treeListRef, scope: treeManager, cancelReveal });
  const [deleteRequest, setDeleteRequest] = useState(null);

  const [selectionMenu, setSelectionMenu] = useState(null);
  useEffect(() => {
    if (!selectionMenu) return undefined;
    const close = (event) => {
      if (event.type === "keydown" && event.key !== "Escape") return;
      if (event.target?.closest?.(".fdt-selection-menu")) return;
      setSelectionMenu(null);
    };
    window.addEventListener("pointerdown", close);
    window.addEventListener("keydown", close);
    return () => { window.removeEventListener("pointerdown", close); window.removeEventListener("keydown", close); };
  }, [selectionMenu]);
  const onRowContextMenu = (event, id) => {
    if (onPickDocument) return;
    const sid = String(id);
    if (draftPartition.protectedContainerIds.has(sid) || draftPartition.readOnlyNodeIds.has(sid)) {
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    const safeIds = selection.contextIds(id).filter(
      (x) => !draftPartition.protectedContainerIds.has(String(x)) && !draftPartition.readOnlyNodeIds.has(String(x)),
    );
    if (!safeIds.length) return;
    setSelectionMenu({ ids: safeIds,
      x: Math.max(0, Math.min(event.clientX, window.innerWidth - 280)),
      y: Math.max(0, Math.min(event.clientY, window.innerHeight - 240)) });
  };

  const toggle = useCallback((id) => {
    cancelReveal();
    const sid = String(id);
    setExpanded((prev) => {
      const next = new Set([...prev].map((x) => String(x)));
      if (next.has(sid)) next.delete(sid);
      else next.add(sid);
      return next;
    });
  }, [cancelReveal]);

  const openDocIdSet = useMemo(() => new Set(normalizedOpenDocIds), [normalizedOpenDocIds]);

  const subtreeContainsOpenDoc = useMemo(
    () =>
      !flat.length || rootId == null
        ? new Map()
        : buildSubtreeContainsOpenDocLookup(treeIndex, rootId, normalizedOpenDocIds),
    [treeIndex, flat.length, rootId, normalizedOpenDocIds],
  );

  const resolvedPanelId = panelId || "cowriter-flowdoc-tree-panel";
  const isDialog = presentation === "dialog";
  const headerTitle =
    pickPanelTitle != null && String(pickPanelTitle).trim()
      ? String(pickPanelTitle).trim()
      : onPickDocument
        ? "选择 FlowDoc 文档"
        : "文档目录";

  return (
    <>
      <div
        className={`cowriter-flowdoc-tree-backdrop${open ? " cowriter-flowdoc-tree-backdrop--visible" : ""}${
          isDialog ? " cowriter-flowdoc-tree-backdrop--fixed" : ""
        }`}
        aria-hidden={!open}
        onClick={onClose}
      />
      <div
        id={resolvedPanelId}
        className={`cowriter-flowdoc-tree-panel${open ? " cowriter-flowdoc-tree-panel--open" : ""}${
          isDialog ? " cowriter-flowdoc-tree-panel--dialog" : ""
        }`}
        role="dialog"
        aria-modal={isDialog ? "true" : "false"}
        aria-label={headerTitle}
        aria-hidden={!open}
      >
        <div className="cowriter-flowdoc-tree-panel-header">
          {headerSlot ? (
            <div className="cowriter-flowdoc-tree-panel-header-slot">{headerSlot}</div>
          ) : (
            <span className="cowriter-flowdoc-tree-panel-title">{headerTitle}</span>
          )}
          <button
            type="button"
            className="cowriter-flowdoc-tree-panel-close"
            onClick={onClose}
            aria-label="关闭文档树"
            title="关闭"
          >
            <X size={16} strokeWidth={2} aria-hidden />
          </button>
        </div>
        <div className="cowriter-flowdoc-tree-panel-body"
          onPointerDownCapture={cancelReveal}
          onWheelCapture={cancelReveal}
          onKeyDownCapture={cancelReveal}>
          <div className="cowriter-flowdoc-tree-search-sticky">
            <div className="cowriter-flowdoc-tree-search">
              <Search className="cowriter-flowdoc-tree-search-icon" size={14} strokeWidth={2} aria-hidden />
              <input
                ref={searchInputRef}
                type="text"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="搜索文档"
                aria-label="搜索文档"
              />
              {query ? (
                <button
                  type="button"
                  className="cowriter-flowdoc-tree-search-clear"
                  onClick={() => setQuery("")}
                  aria-label="清空搜索"
                  title="清空"
                >
                  <X size={12} strokeWidth={2} aria-hidden />
                </button>
              ) : null}
              {onPickDocument ? (
                <button
                  type="button"
                  className="cowriter-flowdoc-tree-search-link"
                  onClick={openPasteDialog}
                  aria-label="粘贴公开分享链接"
                  aria-haspopup="dialog"
                  aria-expanded={pasteOpen}
                  title="粘贴公开分享链接"
                >
                  <Link2 size={14} strokeWidth={2} aria-hidden />
                </button>
              ) : null}
            </div>
          </div>
          {loading ? <p className="cowriter-flowdoc-tree-hint">加载中…</p> : null}
          {!loading && error ? <p className="cowriter-flowdoc-tree-error">{error}</p> : null}
          {rootId && flat.length ? (
            filterSets && filterSets.matched.size === 0 ? (
              <p className="cowriter-flowdoc-tree-hint">无匹配文档</p>
            ) : (
              <div className="cowriter-flowdoc-tree-list" ref={treeListRef}>
                <FlowDocTreeRows
                  treeIndex={treeIndex}
                  parentId={rootId}
                  depth={0}
                  expanded={expanded}
                  toggle={toggle}
                  activeDocId={activeDocId}
                  openDocIdSet={openDocIdSet}
                  subtreeContainsOpenDoc={subtreeContainsOpenDoc}
                  onOpenDocument={onOpenDocument}
                  selection={selection}
                  onRowContextMenu={onRowContextMenu}
                  onPickDocument={onPickDocument}
                  visibleIds={filterSets?.visible || null}
                  excludeIds={draftPartition.hiddenInMainTreeIds}
                />
                {draftPartition.showSection && (!filterSets || visibleDraftGroups.length > 0) ? (
                  draftPartition.mode === "session" ? (
                    <section
                      className="cowriter-flowdoc-drafts-section cowriter-flowdoc-drafts-section--session"
                      data-drafts-mode="session"
                      aria-label={CURRENT_SESSION_DRAFTS_FOLDER_TITLE}
                    >
                      {visibleCurrentDraftGroup ? (() => {
                        const currentFolderOpen = Boolean(filterSets) || currentDraftsOpen;
                        const currentVisibleIds =
                          filterSets && !filterSets.matchedDraftGroups?.has(visibleCurrentDraftGroup.sessionId)
                            ? filterSets.visible
                            : null;
                        const currentHasOpenDescendant = visibleCurrentDraftGroup.folderIds.some(
                          (fid) => subtreeContainsOpenDoc.get(fid) === true,
                        );
                        const showCurrentOpenDot = currentHasOpenDescendant && !currentFolderOpen;
                        return (
                          <div
                            className="cowriter-flowdoc-drafts-current"
                            data-draft-session-id={visibleCurrentDraftGroup.sessionId}
                            data-draft-current-folder="true"
                          >
                            <div
                              className={`cowriter-flowdoc-tree-row cowriter-flowdoc-drafts-folder-row${
                                showCurrentOpenDot ? " cowriter-flowdoc-tree-row--open-path" : ""
                              }`}
                              style={{ paddingLeft: "10px" }}
                              role="button"
                              tabIndex={0}
                              aria-expanded={currentFolderOpen}
                              onClick={(e) => {
                                if (e.target.closest(".cowriter-flowdoc-tree-chevron, .cowriter-flowdoc-drafts-help-btn")) return;
                                setCurrentDraftsOpen((v) => !v);
                              }}
                              onKeyDown={(e) => {
                                if (e.target.closest?.(".cowriter-flowdoc-drafts-help-btn")) return;
                                if (e.key === "Enter" || e.key === " ") {
                                  e.preventDefault();
                                  setCurrentDraftsOpen((v) => !v);
                                }
                              }}
                              onContextMenu={(e) => {
                                e.preventDefault();
                                e.stopPropagation();
                              }}
                            >
                              <button
                                type="button"
                                className={`cowriter-flowdoc-tree-chevron${
                                  currentFolderOpen ? " cowriter-flowdoc-tree-chevron--open" : ""
                                }`}
                                aria-label={currentFolderOpen ? "折叠" : "展开"}
                                aria-expanded={currentFolderOpen}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  setCurrentDraftsOpen((v) => !v);
                                }}
                              >
                                <ChevronRight className="cowriter-flowdoc-tree-chevron-icon" size={14} strokeWidth={2} aria-hidden />
                              </button>
                              <span className="cowriter-flowdoc-tree-icon" aria-hidden>
                                <Folder size={14} strokeWidth={2} />
                              </span>
                              <div className="cowriter-flowdoc-tree-label-with-marker cowriter-flowdoc-drafts-current-label-wrap">
                                <span
                                  className="cowriter-flowdoc-tree-label"
                                  title={CURRENT_SESSION_DRAFTS_FOLDER_TITLE}
                                >
                                  {CURRENT_SESSION_DRAFTS_FOLDER_TITLE}
                                </span>
                                <CurrentSessionDraftsHelpHint agentName={agentDisplayName} />
                                {showCurrentOpenDot ? (
                                  <span className="cowriter-flowdoc-tree-open-marker" aria-hidden>
                                    ·
                                  </span>
                                ) : null}
                              </div>
                            </div>
                            {currentFolderOpen
                              ? visibleCurrentDraftGroup.folderIds.map((fid) => (
                                  <FlowDocTreeRows
                                    key={fid}
                                    treeIndex={treeIndex}
                                    parentId={fid}
                                    depth={1}
                                    expanded={expanded}
                                    toggle={toggle}
                                    activeDocId={activeDocId}
                                    openDocIdSet={openDocIdSet}
                                    subtreeContainsOpenDoc={subtreeContainsOpenDoc}
                                    onOpenDocument={onOpenDocument}
                                    selection={selection}
                                    onRowContextMenu={onRowContextMenu}
                                    onPickDocument={onPickDocument}
                                    visibleIds={currentVisibleIds}
                                    readOnlyNodeIds={draftPartition.readOnlyNodeIds}
                                  />
                                ))
                              : null}
                          </div>
                        );
                      })() : null}
                      {visibleSharedDraftGroups.length > 0 ? (
                        <div
                          className={`cowriter-flowdoc-drafts-shared-section${
                            visibleCurrentDraftGroup ? " cowriter-flowdoc-drafts-shared-section--after-current" : ""
                          }`}
                          data-draft-shared-readonly="true"
                        >
                          <div className="cowriter-flowdoc-drafts-shared-label">已授权对话草稿</div>
                          {visibleSharedDraftGroups.map((group) => {
                            const groupOpen = Boolean(filterSets) || !collapsedDraftGroups.has(group.sessionId);
                            const groupVisibleIds =
                              filterSets && !filterSets.matchedDraftGroups?.has(group.sessionId)
                                ? filterSets.visible
                                : null;
                            const groupHasOpenDescendant = group.folderIds.some(
                              (fid) => subtreeContainsOpenDoc.get(fid) === true,
                            );
                            const showGroupOpenDot = groupHasOpenDescendant && !groupOpen;
                            return (
                              <div
                                key={group.sessionId}
                                className="cowriter-flowdoc-drafts-group"
                                data-draft-session-id={group.sessionId}
                                data-draft-readonly-group="true"
                              >
                                <div
                                  className={`cowriter-flowdoc-tree-row cowriter-flowdoc-drafts-folder-row${
                                    showGroupOpenDot ? " cowriter-flowdoc-tree-row--open-path" : ""
                                  }`}
                                  style={{ paddingLeft: "10px" }}
                                  role="button"
                                  tabIndex={0}
                                  aria-expanded={groupOpen}
                                  onClick={() => toggleDraftGroup(group.sessionId)}
                                  onKeyDown={(e) => {
                                    if (e.key === "Enter" || e.key === " ") {
                                      e.preventDefault();
                                      toggleDraftGroup(group.sessionId);
                                    }
                                  }}
                                  onContextMenu={(e) => {
                                    e.preventDefault();
                                    e.stopPropagation();
                                  }}
                                  title={group.label}
                                >
                                  <button
                                    type="button"
                                    className={`cowriter-flowdoc-tree-chevron${
                                      groupOpen ? " cowriter-flowdoc-tree-chevron--open" : ""
                                    }`}
                                    aria-label={groupOpen ? "折叠" : "展开"}
                                    aria-expanded={groupOpen}
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      toggleDraftGroup(group.sessionId);
                                    }}
                                  >
                                    <ChevronRight className="cowriter-flowdoc-tree-chevron-icon" size={14} strokeWidth={2} aria-hidden />
                                  </button>
                                  <span className="cowriter-flowdoc-tree-icon" aria-hidden>
                                    <Folder size={14} strokeWidth={2} />
                                  </span>
                                  <div className="cowriter-flowdoc-tree-label-with-marker">
                                    <span className="cowriter-flowdoc-tree-label">{group.label}</span>
                                    {showGroupOpenDot ? (
                                      <span className="cowriter-flowdoc-tree-open-marker" aria-hidden>
                                        ·
                                      </span>
                                    ) : null}
                                  </div>
                                  {group.readOnly ? (
                                    <span className="cowriter-flowdoc-drafts-badge">只读</span>
                                  ) : null}
                                  {typeof getAuthHeaders === "function" && currentConversationId ? (
                                    <button
                                      type="button"
                                      className="cowriter-flowdoc-drafts-revoke-btn"
                                      data-draft-revoke-btn="true"
                                      disabled={revokingDraftSid === group.sessionId}
                                      onClick={(e) => handleRevokeDraftVisibility(e, group.sessionId)}
                                      title="从本对话草稿区移除显示（不撤销对话内容访问授权）"
                                      aria-label={`移除 ${group.label} 草稿区可见授权`}
                                    >
                                      {revokingDraftSid === group.sessionId ? "…" : "移除"}
                                    </button>
                                  ) : null}
                                </div>
                                {groupOpen
                                  ? group.folderIds.map((fid) => (
                                      <FlowDocTreeRows
                                        key={fid}
                                        treeIndex={treeIndex}
                                        parentId={fid}
                                        depth={1}
                                        expanded={expanded}
                                        toggle={toggle}
                                        activeDocId={activeDocId}
                                        openDocIdSet={openDocIdSet}
                                        subtreeContainsOpenDoc={subtreeContainsOpenDoc}
                                        onOpenDocument={onOpenDocument}
                                        selection={selection}
                                        onRowContextMenu={onRowContextMenu}
                                        onPickDocument={onPickDocument}
                                        visibleIds={groupVisibleIds}
                                        readOnlyNodeIds={draftPartition.readOnlyNodeIds}
                                      />
                                    ))
                                  : null}
                              </div>
                            );
                          })}
                        </div>
                      ) : null}
                    </section>
                  ) : (
                    <section
                      className="cowriter-flowdoc-drafts-section"
                      data-drafts-mode={draftPartition.mode}
                      aria-label={FLOPS_DRAFTS_SECTION_TITLE}
                    >
                      <button
                        type="button"
                        className="cowriter-flowdoc-drafts-header"
                        aria-expanded={draftsSectionOpen}
                        onClick={() => setDraftsSectionOpen((v) => !v)}
                      >
                        <span
                          className={`cowriter-flowdoc-tree-chevron${draftsSectionOpen ? " cowriter-flowdoc-tree-chevron--open" : ""}`}
                          aria-hidden
                        >
                          <ChevronRight className="cowriter-flowdoc-tree-chevron-icon" size={14} strokeWidth={2} />
                        </span>
                        <span className="cowriter-flowdoc-drafts-title">{FLOPS_DRAFTS_SECTION_TITLE}</span>
                        {draftPartition.totalItems > 0 ? (
                          <span className="cowriter-flowdoc-drafts-count">{draftPartition.totalItems}</span>
                        ) : null}
                      </button>
                      {draftsSectionOpen ? (
                        <div className="cowriter-flowdoc-drafts-body">
                          {visibleDraftGroups.length === 0 ? (
                            <div className="cowriter-flowdoc-drafts-empty">暂无对话草稿</div>
                          ) : (
                            visibleDraftGroups.map((group) => {
                              const groupOpen = Boolean(filterSets) || !collapsedDraftGroups.has(group.sessionId);
                              const groupVisibleIds =
                                filterSets && !filterSets.matchedDraftGroups?.has(group.sessionId)
                                  ? filterSets.visible
                                  : null;
                              return (
                                <div
                                  key={group.sessionId}
                                  className="cowriter-flowdoc-drafts-group"
                                  data-draft-session-id={group.sessionId}
                                >
                                  <button
                                    type="button"
                                    className="cowriter-flowdoc-drafts-group-header"
                                    aria-expanded={groupOpen}
                                    onClick={() => toggleDraftGroup(group.sessionId)}
                                    title={group.label}
                                  >
                                    <span
                                      className={`cowriter-flowdoc-tree-chevron${groupOpen ? " cowriter-flowdoc-tree-chevron--open" : ""}`}
                                      aria-hidden
                                    >
                                      <ChevronRight className="cowriter-flowdoc-tree-chevron-icon" size={13} strokeWidth={2} />
                                    </span>
                                    <span className="cowriter-flowdoc-drafts-group-label">{group.label}</span>
                                  </button>
                                  {groupOpen
                                    ? group.folderIds.map((fid) => (
                                        <FlowDocTreeRows
                                          key={fid}
                                          treeIndex={treeIndex}
                                          parentId={fid}
                                          depth={1}
                                          expanded={expanded}
                                          toggle={toggle}
                                          activeDocId={activeDocId}
                                          openDocIdSet={openDocIdSet}
                                          subtreeContainsOpenDoc={subtreeContainsOpenDoc}
                                          onOpenDocument={onOpenDocument}
                                          selection={selection}
                                          onRowContextMenu={onRowContextMenu}
                                          onPickDocument={onPickDocument}
                                          visibleIds={groupVisibleIds}
                                          readOnlyNodeIds={draftPartition.readOnlyNodeIds}
                                        />
                                      ))
                                    : null}
                                </div>
                              );
                            })
                          )}
                        </div>
                      ) : null}
                    </section>
                  )
                ) : null}
              </div>
            )
          ) : null}
          {!loading && !error && (!rootId || flat.length === 0) ? (
            <p className="cowriter-flowdoc-tree-hint">暂无文档</p>
          ) : null}
          {pasteOpen ? (
            <div
              className="cowriter-flowdoc-tree-paste-overlay"
              role="presentation"
              onClick={closePasteDialog}
            >
              <div
                className="cowriter-flowdoc-tree-paste-card"
                role="dialog"
                aria-modal="true"
                aria-label="粘贴公开分享链接"
                onClick={(e) => e.stopPropagation()}
              >
                <div className="cowriter-flowdoc-tree-paste-card-header">
                  <span>粘贴公开分享链接</span>
                  <button
                    type="button"
                    className="cowriter-flowdoc-tree-paste-card-close"
                    onClick={closePasteDialog}
                    aria-label="关闭"
                    title="关闭"
                  >
                    <X size={14} strokeWidth={2} aria-hidden />
                  </button>
                </div>
                <input
                  type="text"
                  value={pasteValue}
                  onChange={(e) => {
                    setPasteValue(e.target.value);
                    if (pasteError) setPasteError(null);
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !pasteBusy) handlePasteShareLink();
                  }}
                  placeholder="粘贴链接或 doc id"
                  autoFocus
                  disabled={pasteBusy}
                />
                <div className="cowriter-flowdoc-tree-paste-card-actions">
                  <button
                    type="button"
                    onClick={handlePasteShareLink}
                    disabled={pasteBusy || !pasteValue.trim()}
                  >
                    {pasteBusy ? "解析中…" : "引用"}
                  </button>
                </div>
                {pasteError ? (
                  <p className="cowriter-flowdoc-tree-error" role="alert">{pasteError}</p>
                ) : null}
              </div>
            </div>
          ) : null}
        </div>
      </div>
      {deleteRequest ? <TreeDeleteDialog request={deleteRequest} flat={flat} treeManager={treeManager}
        onClose={() => setDeleteRequest(null)}
        onChanged={() => window.dispatchEvent(new CustomEvent("flowdocDocTreeChanged"))} /> : null}
      {selectionMenu && !onPickDocument ? createPortal(
        <div className="fdt-selection-menu" role="menu" style={{ left: selectionMenu.x, top: selectionMenu.y }}>
          <TreeSelectionActions ids={selectionMenu.ids} flat={flat} treeManager={treeManager}
            onRequestDelete={ids => setDeleteRequest({ ids })}
                  onClearSelection={selection.clearSelection}
            onClose={() => setSelectionMenu(null)}
            onChanged={() => window.dispatchEvent(new CustomEvent("flowdocDocTreeChanged"))} />
        </div>, document.body) : null}
    </>
  );
}

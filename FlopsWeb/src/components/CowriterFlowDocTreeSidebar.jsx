import TreeDeleteDialog from "./TreeDeleteDialog.jsx";
import { createPortal } from "react-dom";
import { useTreeSelection } from "./useTreeSelection.js";
import TreeSelectionActions from "./TreeSelectionActions.jsx";
import "./treeSelection.css";
import { useTreeReveal } from "./useTreeReveal.js";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronRight, Folder, Link2, Search, X } from "lucide-react";
import {
  FileText as FlowDocFileTextIcon,
  FileTextWithChildren,
  FileTextWithChildrenOpened,
} from "../icons/Icons.jsx";

function itemLabel(item) {
  if (!item || typeof item !== "object") return "";
  const raw = item.name ?? item.title ?? item.display_name ?? item.label;
  if (raw == null) return String(item.id || "");
  const s = String(raw).trim();
  return s || String(item.id || "");
}

function sortSiblings(nodes, parentNode) {
  if (parentNode?.children && Array.isArray(parentNode.children) && parentNode.children.length > 0) {
    const orderMap = new Map();
    parentNode.children.forEach((id, idx) => orderMap.set(String(id), idx));
    return [...nodes].sort((a, b) => {
      const ia = orderMap.has(String(a.id)) ? orderMap.get(String(a.id)) : Infinity;
      const ib = orderMap.has(String(b.id)) ? orderMap.get(String(b.id)) : Infinity;
      if (ia !== ib) return ia - ib;
      return (a.createdAt || 0) - (b.createdAt || 0);
    });
  }
  return [...nodes].sort((a, b) => (a.createdAt || 0) - (b.createdAt || 0));
}

function idEq(a, b) {
  if (a == null && b == null) return true;
  if (a == null || b == null) return false;
  return String(a) === String(b);
}

/** 会话树根之下含带子文档的文档等非文件夹节点，也需计入路径展开 id（沿用原名导出 callers）。 */
function ancestorFolderIdsToReveal(flat, rootId, activeDocId) {
  if (!Array.isArray(flat) || !flat.length || activeDocId == null || activeDocId === "") return [];
  const byId = new Map();
  for (const n of flat) {
    if (n && n.id != null) byId.set(String(n.id), n);
  }
  const doc = byId.get(String(activeDocId));
  if (!doc) return [];
  const ids = [];
  let pid = doc.parentId;
  while (pid != null && pid !== undefined && !idEq(pid, rootId)) {
    ids.push(pid);
    const parent = byId.get(String(pid));
    if (!parent) break;
    pid = parent.parentId;
  }
  return ids;
}

function treeNodeHasChildren(tree, nodeId) {
  return tree.some((n) => n.parentId == nodeId);
}

/** id → 子树内是否存在 Cowriter 标签栏已打开的文档（用于路径 ·） */
function buildSubtreeContainsOpenDocLookup(flat, rootId, openDocIds) {
  const map = new Map();
  if (!Array.isArray(flat) || !flat.length || rootId == null) return map;
  const opens = Array.isArray(openDocIds)
    ? [...new Set(openDocIds.filter((id) => id != null && id !== "").map(String))]
    : [];
  if (!opens.length) return map;

  const byId = new Map();
  for (const n of flat) {
    if (n && n.id != null) byId.set(String(n.id), n);
  }

  for (const oid of opens) {
    let cur = byId.get(String(oid));
    let guard = 0;
    while (cur && guard++ < 8192) {
      map.set(String(cur.id), true);
      const pid = cur.parentId;
      if (pid == null || idEq(pid, rootId)) {
        map.set(String(rootId), true);
        break;
      }
      cur = byId.get(String(pid));
      if (!cur) break;
    }
  }

  return map;
}

/**
 * 路径上显示 ·；若节点已展开且某一「直接子节点」子树仍含已打开文档，则由下层展示 ·。
 * 标签栏已打开的文档行不显示 ·（由调用方结合 openDocIdSet 排除）。
 */
function shouldShowOpenDotMarker(tree, node, expanded, subtreeContainsOpenDoc) {
  const sid = String(node.id);
  if (subtreeContainsOpenDoc.get(sid) !== true) return false;
  if (!expanded.has(sid)) return true;
  const children = sortSiblings(tree.filter((n) => n.parentId == node.id), node);
  const directChildCoversOpen = children.some(
    (ch) => subtreeContainsOpenDoc.get(String(ch.id)) === true,
  );
  return !directChildCoversOpen;
}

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

function FlowDocTreeDocGlyph({ nodeType, hasKids, branchOpen }) {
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
  tree,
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
}) {
  const children = useMemo(
    () => {
      const parentNode = tree.find((n) => String(n.id) === String(parentId));
      const all = sortSiblings(tree.filter((n) => n.parentId == parentId), parentNode);
      return visibleIds ? all.filter((n) => visibleIds.has(String(n.id))) : all;
    },
    [tree, parentId, visibleIds],
  );

  return (
    <>
      {children.map((node) => {
        const isOpenableDoc = isOpenableDocType(node.type);
        const open = expanded.has(String(node.id));
        const hasKids = treeNodeHasChildren(tree, node.id);
        const label = itemLabel(node);
        const active = isOpenableDoc && idEq(node.id, activeDocId);
        const isOpenTab = isOpenableDoc && openDocIdSet.has(String(node.id));
        const dotEligible = shouldShowOpenDotMarker(tree, node, expanded, subtreeContainsOpenDoc);
        const showOpenCheck = isOpenTab || active;
        const showOpenDotMarker = dotEligible && !showOpenCheck;

        return (
          <React.Fragment key={node.id}>
            <div
              onContextMenu={(event) => onRowContextMenu(event, node.id)}
              data-fdt-id={String(node.id)}
              data-selected={selection.selected.has(String(node.id)) ? "true" : "false"}
              onMouseDown={(e) => { if (e.shiftKey || e.metaKey || e.ctrlKey) e.preventDefault(); }}
              onClick={(e) => {
                if (e.target.closest("input, .cowriter-flowdoc-tree-chevron, .cowriter-flowdoc-tree-row-more")) return;
                if (!selection.selectRow(e, node.id) || !isOpenableDoc) return;
                if (onPickDocument) onPickDocument(String(node.id), { label });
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
                <FlowDocTreeDocGlyph nodeType={node.type} hasKids={hasKids} branchOpen={open} />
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
                tree={tree}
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
}) {
  const [flat, setFlat] = useState([]);
  const [rootId, setRootId] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [expanded, setExpanded] = useState(() => new Set());
  const treeListRef = useRef(null);
  const flatRef = useRef(flat);
  useEffect(() => { flatRef.current = flat; }, [flat]);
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
    if (!flatRef.current.length) setLoading(true);
    setError(null);
    try {
      const root = await treeManager.getRootFolder();
      const tree = await treeManager.getTree();
      setRootId(root?.id ?? null);
      setFlat(Array.isArray(tree) ? tree : []);
      setExpanded((prev) => {
        if (root?.id == null || prev.has(String(root.id))) return prev;
        return new Set(prev).add(String(root.id));
      });
    } catch (e) {
      if (!flatRef.current.length) {
        setFlat([]);
        setRootId(null);
        setError(e?.message || "加载文档树失败");
      }
    } finally {
      setLoading(false);
    }
  }, [treeManager]);

  const normalizedOpenDocIds = useMemo(() => {
    if (!Array.isArray(openDocIds)) return [];
    return [...new Set(openDocIds.filter((id) => id != null && id !== "").map(String))];
  }, [openDocIds]);

  const openDocIdsFingerprint = useMemo(() => [...normalizedOpenDocIds].sort().join("\u001e"), [normalizedOpenDocIds]);

  /** 搜索：实时按节点名称过滤树；匹配命中后保留祖先路径，自动展开。 */
  const filterSets = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q || !flat.length) return null;
    const byId = new Map();
    for (const n of flat) if (n?.id != null) byId.set(String(n.id), n);
    const matched = new Set();
    for (const n of flat) {
      const name = itemLabel(n).toLowerCase();
      if (name && name.includes(q)) matched.add(String(n.id));
    }
    const visible = new Set(matched);
    for (const mid of matched) {
      let cur = byId.get(mid);
      while (cur && cur.parentId != null) {
        const pid = String(cur.parentId);
        if (visible.has(pid)) break;
        visible.add(pid);
        cur = byId.get(pid);
      }
    }
    if (rootId != null) visible.add(String(rootId));
    return { matched, visible };
  }, [query, flat, rootId]);

  useEffect(() => {
    if (!filterSets) return;
    setExpanded((prev) => {
      const next = new Set([...prev].map((x) => String(x)));
      for (const id of filterSets.visible) next.add(id);
      return next;
    });
  }, [filterSets]);

  /** 侧边栏打开时：初次加载；已打开标签集合变化时重新拉树，否则 flat 可能不含新文档节点，路径 · 会不准 */
  useEffect(() => {
    if (!open) return;
    void load();
  }, [open, load, openDocIdsFingerprint]);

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

  const { cancelReveal } = useTreeReveal({
    open, activeDocId, autoRevealActive, revealTarget, onRevealed,
    scope: treeManager, flat, rootId, expanded, setExpanded, treeListRef,
    ancestorFolderIdsToReveal, visibilityKey: query,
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
    event.preventDefault();
    event.stopPropagation();
    setSelectionMenu({ ids: selection.contextIds(id),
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
        : buildSubtreeContainsOpenDocLookup(flat, rootId, normalizedOpenDocIds),
    [flat, rootId, normalizedOpenDocIds],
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
                  tree={flat}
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
                />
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

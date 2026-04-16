import React, { useCallback, useEffect, useMemo, useState } from "react";
import { ChevronRight, FileText, Folder, X } from "lucide-react";

function itemLabel(item) {
  if (!item || typeof item !== "object") return "";
  const raw = item.name ?? item.title ?? item.display_name ?? item.label;
  if (raw == null) return String(item.id || "");
  const s = String(raw).trim();
  return s || String(item.id || "");
}

function sortSiblings(nodes) {
  return [...nodes].sort((a, b) => (a.createdAt || 0) - (b.createdAt || 0));
}

function FlowDocTreeRows({ tree, parentId, depth, expanded, toggle, activeDocId, onOpenDocument }) {
  const children = useMemo(
    () => sortSiblings(tree.filter((n) => n.parentId == parentId)),
    [tree, parentId],
  );

  return (
    <>
      {children.map((node) => {
        const isFolder = node.type === "folder";
        const isOpenableDoc =
          node.type === "document" || node.type === "paper";
        const open = expanded.has(node.id);
        const hasKids = isFolder && tree.some((n) => n.parentId == node.id);
        const label = itemLabel(node);
        const active = isOpenableDoc && node.id === activeDocId;

        return (
          <React.Fragment key={node.id}>
            <div
              className={`cowriter-flowdoc-tree-row${active ? " cowriter-flowdoc-tree-row--active" : ""}`}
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
              {isFolder ? (
                <span className="cowriter-flowdoc-tree-icon" aria-hidden>
                  <Folder size={14} strokeWidth={2} />
                </span>
              ) : (
                <span className="cowriter-flowdoc-tree-icon" aria-hidden>
                  <FileText size={14} strokeWidth={2} />
                </span>
              )}
              {isOpenableDoc ? (
                <button
                  type="button"
                  className="cowriter-flowdoc-tree-label-btn"
                  title={label}
                  onClick={(e) => onOpenDocument(node.id, e)}
                >
                  {label}
                </button>
              ) : (
                <span className="cowriter-flowdoc-tree-label">{label}</span>
              )}
            </div>
            {isFolder && hasKids && open ? (
              <FlowDocTreeRows
                tree={tree}
                parentId={node.id}
                depth={depth + 1}
                expanded={expanded}
                toggle={toggle}
                activeDocId={activeDocId}
                onOpenDocument={onOpenDocument}
              />
            ) : null}
          </React.Fragment>
        );
      })}
    </>
  );
}

/**
 * 从文档区左侧滑出的 FlowDoc 文档树（与 DocTreeManager / tx API 一致）。
 */
export default function CowriterFlowDocTreeSidebar({
  open,
  onClose,
  treeManager,
  activeDocId,
  onOpenDocument,
}) {
  const [flat, setFlat] = useState([]);
  const [rootId, setRootId] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [expanded, setExpanded] = useState(() => new Set());

  const load = useCallback(async () => {
    if (!treeManager) return;
    setLoading(true);
    setError(null);
    try {
      const root = await treeManager.getRootFolder();
      const tree = await treeManager.getTree();
      setRootId(root?.id ?? null);
      setFlat(Array.isArray(tree) ? tree : []);
      setExpanded((prev) => {
        const next = new Set(prev);
        if (root?.id) next.add(root.id);
        return next;
      });
    } catch (e) {
      setFlat([]);
      setRootId(null);
      setError(e?.message || "加载文档树失败");
    } finally {
      setLoading(false);
    }
  }, [treeManager]);

  useEffect(() => {
    if (!open) return;
    void load();
  }, [open, load]);

  const toggle = useCallback((id) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  return (
    <>
      <div
        className={`cowriter-flowdoc-tree-backdrop${open ? " cowriter-flowdoc-tree-backdrop--visible" : ""}`}
        aria-hidden={!open}
        onClick={onClose}
      />
      <div
        id="cowriter-flowdoc-tree-panel"
        className={`cowriter-flowdoc-tree-panel${open ? " cowriter-flowdoc-tree-panel--open" : ""}`}
        role="dialog"
        aria-modal="false"
        aria-label="FlowDoc 文档树"
        aria-hidden={!open}
      >
        <div className="cowriter-flowdoc-tree-panel-header">
          <span className="cowriter-flowdoc-tree-panel-title">文档目录</span>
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
        <div className="cowriter-flowdoc-tree-panel-body">
          {loading ? <p className="cowriter-flowdoc-tree-hint">加载中…</p> : null}
          {!loading && error ? <p className="cowriter-flowdoc-tree-error">{error}</p> : null}
          {!loading && !error && rootId && flat.length ? (
            <div className="cowriter-flowdoc-tree-list">
              <FlowDocTreeRows
                tree={flat}
                parentId={rootId}
                depth={0}
                expanded={expanded}
                toggle={toggle}
                activeDocId={activeDocId}
                onOpenDocument={onOpenDocument}
              />
            </div>
          ) : null}
          {!loading && !error && (!rootId || flat.length === 0) ? (
            <p className="cowriter-flowdoc-tree-hint">暂无文档</p>
          ) : null}
        </div>
      </div>
    </>
  );
}

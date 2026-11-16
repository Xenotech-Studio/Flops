import React from "react";
import { selectionRoots } from "./useTreeSelection.js";

export default function TreeSelectionActions({ ids, flat, treeManager, onClose, onRequestDelete, onClearSelection }) {
  const items = ids.map(id => flat.find(node => String(node.id) === String(id))).filter(Boolean);
  const roots = selectionRoots(flat, items.map(node => String(node.id)));
  const canDelete = items.length > 0 && roots.every(id =>
    flat.find(node => String(node.id) === id)?.parentId != null) &&
    typeof treeManager?.deleteItems === "function";
  return <div className="fdt-selection-actions">
    <div className="fdt-selection-summary">已选 {items.length} 项</div>
    <button type="button" role="menuitem" disabled={!canDelete}
      onClick={() => { onRequestDelete(items.map(node => String(node.id))); onClose(); }}>
      删除所选（{items.length}）
    </button>
    <button type="button" role="menuitem" disabled>移动所选（暂不可用）</button>
    {items.length > 0 && onClearSelection ? <button type="button" role="menuitem"
      onClick={() => { onClearSelection(); onClose(); }}>取消选择</button> : null}
    <button type="button" role="menuitem" onClick={onClose}>关闭菜单</button>
  </div>;
}

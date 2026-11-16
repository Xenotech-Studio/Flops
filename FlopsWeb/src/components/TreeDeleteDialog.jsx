import React, { useRef, useState } from "react";
import ConfirmDialog from "./ConfirmDialog.jsx";
import { selectionRoots } from "./useTreeSelection.js";
import "./treeSelection.css";

/** One confirmation, one batch request. Keep this outside the context-menu lifetime. */
export default function TreeDeleteDialog({ request, flat, treeManager, onClose, onChanged }) {
  // Freeze the confirmed scope while background tree refreshes continue.
  const [items] = useState(() => request.ids.map(id => flat.find(node => String(node.id) === String(id))).filter(Boolean));
  const [roots] = useState(() => selectionRoots(flat, items.map(node => String(node.id))));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const inFlight = useRef(false);
  const cancel = () => { if (!inFlight.current) onClose(); };
  async function remove() {
    if (inFlight.current || !roots.length) return;
    inFlight.current = true; setBusy(true); setError(null);
    try {
      // Preserve Desktop's existing single-item endpoint; multi-selection never loops it.
      if (request.single) await treeManager.deleteItem(roots[0]);
      else {
        const result = await treeManager.deleteItems(roots);
        const deleted = new Set(result.deleted_ids);
        for (const node of flat) {
          if (deleted.has(String(node.id)) && node.parentId != null) treeManager.invalidateItemCache?.(node.parentId);
        }
        window.dispatchEvent(new CustomEvent("flowdocTreeItemsDeleted", { detail: { deleted_ids: result.deleted_ids } }));
      }
      onChanged(); onClose();
    } catch (err) { setError(err?.message || "删除失败，请重试"); }
    finally { inFlight.current = false; setBusy(false); }
  }
  return <ConfirmDialog isOpen title={`删除${items.length}项？`} className="fdt-delete-dialog"
    confirmText={busy ? "删除中…" : "删除"} cancelText="取消" busy={busy}
    onConfirm={remove} onCancel={cancel}>
    <ul className="fdt-delete-names" tabIndex={0} aria-label="待删除项目">
      {items.map(node => { const name = node.name || node.title || String(node.id);
        return <li key={node.id} title={name}>{name}</li>; })}
    </ul>
    <p className="fdt-delete-scope">已选 {items.length} 项，合并重复子项后，删除 {roots.length} 项及其全部子项（包括未选中的后代）。此操作不可撤销。</p>
    {error ? <p className="fdt-delete-error" role="alert">{error}</p> : null}
  </ConfirmDialog>;
}

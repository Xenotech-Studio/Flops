import { useMemo, useState } from "react";
export { selectionRoots } from "./treeSelectionModel.js";

export function useTreeSelection({ flat, treeListRef, scope, cancelReveal }) {
  const [stored, setStored] = useState({ ids: [], anchor: null, scope, flat });
  const validIds = useMemo(() => new Set(flat.map(node => String(node.id))), [flat]);
  let current = stored;
  // Reconcile props before rendering rows, so removed IDs cannot reappear as
  // selected after a later refresh. The identity guard makes this update finite.
  if (stored.scope !== scope || stored.flat !== flat) {
    current = stored.scope !== scope
      ? { ids: [], anchor: null, scope, flat }
      : { ...stored, flat, ids: stored.ids.filter(id => validIds.has(id)),
        anchor: validIds.has(stored.anchor) ? stored.anchor : null };
    setStored(current);
  }
  const selected = new Set(current.ids);

  function clearSelection() {
    cancelReveal();
    setStored({ ...current, ids: [], anchor: null });
  }
  function selectOnly(id) {
    cancelReveal();
    setStored({ ...current, ids: [String(id)], anchor: String(id) });
  }
  function selectRow(event, id) {
    cancelReveal();
    const sid = String(id);
    if (event.shiftKey) {
      // DOM order is the rendered order, including search filtering and collapse.
      const visible = Array.from(treeListRef.current?.querySelectorAll("[data-fdt-id]") || [])
        .map(row => row.dataset.fdtId);
      const from = visible.indexOf(current.anchor), to = visible.indexOf(sid);
      if (from >= 0 && to >= 0) setStored({ ...current, ids: visible.slice(Math.min(from, to), Math.max(from, to) + 1) });
      else selectOnly(sid);
      return false;
    }
    if (event.metaKey || event.ctrlKey) {
      setStored({ ...current, ids: selected.has(sid) ? current.ids.filter(value => value !== sid) : [...selected, sid], anchor: sid });
      return false;
    }
    selectOnly(sid);
    return true;
  }
  function contextIds(id) {
    cancelReveal();
    const sid = String(id);
    if (selected.has(sid)) return [...selected];
    selectOnly(sid);
    return [sid];
  }
  return { selected, selectRow, selectOnly, contextIds, clearSelection };
}

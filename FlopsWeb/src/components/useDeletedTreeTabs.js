import { useEffect } from "react";
import { flushSync } from "react-dom";

let closingDeletedTabs = false;
export const isClosingDeletedTreeTabs = () => closingDeletedTabs;

/** Reuse host tab-close semantics, including persistence and active-tab fallback. */
export function useDeletedTreeTabs(openDocIds, onCloseDoc) {
  useEffect(() => {
    const onDeleted = event => {
      const ids = event.detail?.deleted_ids;
      if (!Array.isArray(ids) || typeof onCloseDoc !== "function") return;
      const deleted = new Set(ids.map(String));
      for (const id of openDocIds.filter(id => deleted.has(String(id)))) {
        // DocsWorkspace reads a ref when closing: commit each close before the next.
        closingDeletedTabs = true;
        try { flushSync(() => onCloseDoc(id)); }
        finally { closingDeletedTabs = false; }
      }
    };
    window.addEventListener("flowdocTreeItemsDeleted", onDeleted);
    return () => window.removeEventListener("flowdocTreeItemsDeleted", onDeleted);
  }, [openDocIds, onCloseDoc]);
}

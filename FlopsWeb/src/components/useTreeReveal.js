import { isClosingDeletedTreeTabs } from "./useDeletedTreeTabs.js";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

/** Only reveal an offscreen row; never recenter a row the user can already see. */
export function revealTreeRow(row) {
  const viewport = row.closest(".cowriter-flowdoc-tree-panel-body");
  if (!viewport) return;
  const bounds = viewport.getBoundingClientRect();
  const search = viewport.querySelector(".cowriter-flowdoc-tree-search-sticky");
  const visibleTop = Math.max(bounds.top, search?.getBoundingClientRect().bottom ?? bounds.top);
  const rect = row.getBoundingClientRect();
  if (rect.top < visibleTop || rect.bottom > bounds.bottom) {
    row.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "instant" });
    // scrollIntoView does not account for the sticky search box covering a row.
    const top = row.getBoundingClientRect().top;
    if (top < visibleTop) viewport.scrollBy({ top: top - visibleTop, behavior: "instant" });
  }
}

/** Navigation is an intent, not a side effect of refreshing or expanding the tree.
 * Keep a missing target pending until data and its rendered ancestors are ready.
 * The two hosts deliberately keep this small hook local (no editor-core coupling).
 */
export function useTreeReveal({ open, activeDocId, autoRevealActive = true,
  revealTarget = null, onRevealed, scope, flat, rootId, expanded, setExpanded,
  treeListRef, ancestorFolderIdsToReveal, visibilityKey }) {
  const nonce = revealTarget?.nonce;
  const manualId = String(revealTarget?.docId ?? "");
  const previous = useRef(null);
  const pending = useRef(null);
  const [flash, setFlash] = useState(null);
  const cancelReveal = useCallback(() => { pending.current = null; }, []);

  // Check intent before attempting a pending request, including when data and a
  // newer navigation arrive in the same commit. No asynchronous scroll callback.
  useLayoutEffect(() => {
    const active = activeDocId == null ? "" : String(activeDocId);
    const prev = previous.current;
    const navigation = !prev || prev.open !== open || prev.active !== active ||
      prev.scope !== scope || prev.auto !== autoRevealActive;
    const manual = nonce != null && (!prev || prev.nonce !== nonce || prev.manualId !== manualId);
    previous.current = { open, active, scope, auto: autoRevealActive,
      // Retain the accepted token when the host acknowledges by clearing props.
      nonce: nonce ?? prev?.nonce, manualId: nonce == null ? prev?.manualId : manualId };
    if (navigation) {
      // Closing deleted tabs chooses a fallback; it is not a navigation intent.
      pending.current = open && autoRevealActive && active && !isClosingDeletedTreeTabs() ? { id: active, manual: false } : null;
    }
    if (manual) {
      pending.current = manualId ? { id: manualId, manual: true } : null;
      // Acknowledge receipt, not successful rendering: the local pending request
      // survives this prop being cleared and is superseded by newer user intent.
      onRevealed?.();
    }
    if (!open) return;
    const request = pending.current;
    if (!request || rootId == null || !flat.some(n => String(n.id) === request.id)) return;
    const ancestors = [String(rootId), ...ancestorFolderIdsToReveal(flat, rootId, request.id).map(String)];
    if (ancestors.some(id => !expanded.has(id))) {
      setExpanded(prevExpanded => {
        const next = new Set(prevExpanded);
        for (const id of ancestors) next.add(id);
        return next.size === prevExpanded.size ? prevExpanded : next;
      });
      return;
    }
    const row = Array.from(treeListRef.current?.querySelectorAll("[data-fdt-id]") || [])
      .find(el => el.dataset.fdtId === request.id);
    if (!row) return;
    pending.current = null;
    revealTreeRow(row);
    if (request.manual) setFlash({ id: request.id });
  }, [open, activeDocId, autoRevealActive, nonce, manualId, scope, flat, rootId,
    expanded, setExpanded, treeListRef, ancestorFolderIdsToReveal, onRevealed, visibilityKey]);

  // Highlight lifetime must not cause another scroll, even during tree refreshes.
  useEffect(() => {
    if (!flash) return undefined;
    const timer = window.setTimeout(() => setFlash(null), 1600);
    return () => window.clearTimeout(timer);
  }, [flash]);
  return { revealFlashId: flash?.id ?? null, cancelReveal };
}

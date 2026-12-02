// Pure tree-selection helpers shared by useTreeSelection, TreeSelectionActions,
// and TreeDeleteDialog. Selected descendants are already covered by their selected
// ancestor; parent links are walked with a cycle guard for malformed data.

function buildById(flat, { firstWins = false } = {}) {
  const byId = new Map();
  if (!Array.isArray(flat)) return byId;
  for (let i = 0; i < flat.length; i++) {
    const node = flat[i];
    if (!node) continue;
    const key = String(node.id);
    if (!firstWins || !byId.has(key)) byId.set(key, node);
  }
  return byId;
}

function collectRoots(byId, selected) {
  const roots = [];
  for (const id of selected) {
    let parent = byId.get(id)?.parentId;
    let covered = false;
    if (parent != null) {
      let seen = null;
      while (parent != null) {
        const key = String(parent);
        if (key === id || (seen && seen.has(key))) break;
        if (selected.has(key)) {
          covered = true;
          break;
        }
        if (!seen) seen = new Set([id]);
        seen.add(key);
        parent = byId.get(key)?.parentId;
      }
    }
    if (!covered) roots.push(id);
  }
  return roots;
}

export function selectionRoots(flat, ids) {
  if (!Array.isArray(flat) || flat.length === 0 || !Array.isArray(ids) || ids.length === 0) {
    return [];
  }
  const byId = buildById(flat, { firstWins: false });
  const selected = new Set();
  for (let i = 0; i < ids.length; i++) {
    const key = String(ids[i]);
    if (byId.has(key)) selected.add(key);
  }
  if (selected.size === 0) return [];
  return collectRoots(byId, selected);
}

/**
 * Single-pass index resolution for TreeSelectionActions / TreeDeleteDialog:
 * builds byId once (first-match to preserve flat.find semantics), resolves ordered
 * items (preserving duplicate ids and skipping missing ids), computes minimal roots,
 * and checks whether every root has a non-null parentId.
 */
export function resolveTreeSelection(flat, ids) {
  if (!Array.isArray(flat) || flat.length === 0 || !Array.isArray(ids) || ids.length === 0) {
    return { items: [], roots: [], canDeleteRoots: false };
  }
  const byId = buildById(flat, { firstWins: true });
  const items = [];
  const selected = new Set();
  for (let i = 0; i < ids.length; i++) {
    const key = String(ids[i]);
    const node = byId.get(key);
    if (!node) continue;
    items.push(node);
    selected.add(key);
  }
  if (items.length === 0) {
    return { items: [], roots: [], canDeleteRoots: false };
  }
  const roots = collectRoots(byId, selected);
  let canDeleteRoots = true;
  for (let i = 0; i < roots.length; i++) {
    if (byId.get(roots[i])?.parentId == null) {
      canDeleteRoots = false;
      break;
    }
  }
  return { items, roots, canDeleteRoots };
}

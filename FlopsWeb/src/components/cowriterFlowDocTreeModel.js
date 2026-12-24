/**
 * Pure data helpers and single-pass index for CowriterFlowDocTreeSidebar.
 *
 * Indexing `flat` once per tree snapshot avoids O(N) full-array scans and
 * repeated sibling sorting on every expanded parent and rendered row.
 */

const EMPTY_NODES = Object.freeze([]);

const SESSION_DRAFT_PREFIX = "session-drafts-";
const DRAFT_ROOT_DISPLAY_NAME = "对话草稿箱";

export function itemLabel(item) {
  if (!item || typeof item !== "object") return "";
  const meta = item.meta && typeof item.meta === "object" ? item.meta : null;
  if (item.type === "folder") {
    const rawName = String(item.name ?? "").trim();
    if (meta?.systemRole === "session_drafts_root") {
      return String(meta.displayName || DRAFT_ROOT_DISPLAY_NAME).trim() || DRAFT_ROOT_DISPLAY_NAME;
    }
    if (meta?.systemRole === "session_draft_area" || rawName.startsWith(SESSION_DRAFT_PREFIX)) {
      const sid = String(
        meta?.sessionId || (rawName.startsWith(SESSION_DRAFT_PREFIX) ? rawName.slice(SESSION_DRAFT_PREFIX.length) : ""),
      ).trim();
      const base = String(meta?.displayName || DRAFT_ROOT_DISPLAY_NAME).trim() || DRAFT_ROOT_DISPLAY_NAME;
      return sid ? `${base} · ${sid.slice(0, 8)}` : base;
    }
  }
  const raw = item.name ?? item.title ?? item.display_name ?? item.label;
  if (raw == null) return String(item.id || "");
  const s = String(raw).trim();
  return s || String(item.id || "");
}

export function idEq(a, b) {
  if (a == null && b == null) return true;
  if (a == null || b == null) return false;
  return String(a) === String(b);
}

function idKey(id) {
  return id == null ? null : String(id);
}

export function sortSiblings(nodes, parentNode) {
  if (parentNode?.children && Array.isArray(parentNode.children) && parentNode.children.length > 0) {
    const orderMap = new Map();
    parentNode.children.forEach((id, idx) => orderMap.set(String(id), idx));
    return [...nodes].sort((a, b) => {
      const ia = orderMap.get(String(a.id)) ?? Infinity;
      const ib = orderMap.get(String(b.id)) ?? Infinity;
      if (ia !== ib) return ia - ib;
      return (a.createdAt || 0) - (b.createdAt || 0);
    });
  }
  return [...nodes].sort((a, b) => (a.createdAt || 0) - (b.createdAt || 0));
}

/**
 * Build ID and sorted parent->children indexes once per `flat` snapshot.
 * Complexity: O(N + sum_p k_p log k_p), where k_p is each parent's child count
 * (each sibling group with k_p > 1 is sorted at most once).
 */
export function buildFlowDocTreeIndex(flat) {
  const byId = new Map();
  const childrenByParent = new Map();
  if (!Array.isArray(flat) || !flat.length) {
    return { byId, childrenByParent };
  }

  for (let i = 0; i < flat.length; i++) {
    const node = flat[i];
    if (!node || typeof node !== "object") continue;
    if (node.id != null) {
      byId.set(String(node.id), node);
    }
    const pKey = idKey(node.parentId);
    let siblings = childrenByParent.get(pKey);
    if (!siblings) {
      siblings = [];
      childrenByParent.set(pKey, siblings);
    }
    siblings.push(node);
  }

  for (const [pKey, siblings] of childrenByParent.entries()) {
    if (siblings.length <= 1) continue;
    const parentNode = pKey != null ? byId.get(pKey) : undefined;
    childrenByParent.set(pKey, sortSiblings(siblings, parentNode));
  }

  return { byId, childrenByParent };
}

export function getSortedChildren(index, parentId) {
  if (!index?.childrenByParent) return EMPTY_NODES;
  return index.childrenByParent.get(idKey(parentId)) ?? EMPTY_NODES;
}

export function getVisibleChildren(index, parentId, visibleIds) {
  const all = getSortedChildren(index, parentId);
  if (!visibleIds || !all.length) return all;
  return all.filter((n) => visibleIds.has(String(n.id)));
}

export function treeNodeHasChildren(index, nodeId) {
  return getSortedChildren(index, nodeId).length > 0;
}

/** 会话树根之下含带子文档的文档等非文件夹节点，也需计入路径展开 id（沿用原名导出 callers）。 */
export function ancestorFolderIdsToReveal(flatOrIndex, rootId, activeDocId) {
  if (activeDocId == null || activeDocId === "") return [];
  const byId = Array.isArray(flatOrIndex)
    ? buildFlowDocTreeIndex(flatOrIndex).byId
    : flatOrIndex?.byId;
  if (!byId || !byId.size) return [];

  const doc = byId.get(String(activeDocId));
  if (!doc) return [];
  const ids = [];
  const seen = new Set([String(activeDocId)]);
  let pid = doc.parentId;
  let guard = 0;
  while (pid != null && pid !== undefined && !idEq(pid, rootId) && guard++ < 8192) {
    const spid = String(pid);
    if (seen.has(spid)) break;
    seen.add(spid);
    ids.push(pid);
    const parent = byId.get(spid);
    if (!parent) break;
    pid = parent.parentId;
  }
  return ids;
}

/** id → 子树内是否存在 Cowriter 标签栏已打开的文档（用于路径 ·） */
export function buildSubtreeContainsOpenDocLookup(flatOrIndex, rootId, openDocIds) {
  const map = new Map();
  if (rootId == null) return map;
  const byId = Array.isArray(flatOrIndex)
    ? buildFlowDocTreeIndex(flatOrIndex).byId
    : flatOrIndex?.byId;
  if (!byId || !byId.size) return map;

  const opens = Array.isArray(openDocIds)
    ? [...new Set(openDocIds.filter((id) => id != null && id !== "").map(String))]
    : [];
  if (!opens.length) return map;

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
export function shouldShowOpenDotMarker(index, node, expanded, subtreeContainsOpenDoc) {
  const sid = String(node.id);
  if (subtreeContainsOpenDoc.get(sid) !== true) return false;
  if (!expanded.has(sid)) return true;
  const children = getSortedChildren(index, node.id);
  const directChildCoversOpen = children.some(
    (ch) => subtreeContainsOpenDoc.get(String(ch.id)) === true,
  );
  return !directChildCoversOpen;
}

/** 搜索：实时按节点名称过滤树；匹配命中后保留祖先路径，自动展开。 */
export function computeFilterSets(index, flat, rootId, query) {
  const q = String(query || "").trim().toLowerCase();
  if (!q || !Array.isArray(flat) || !flat.length) return null;
  const byId = index?.byId || buildFlowDocTreeIndex(flat).byId;
  const matched = new Set();
  for (let i = 0; i < flat.length; i++) {
    const n = flat[i];
    if (!n) continue;
    const name = itemLabel(n).toLowerCase();
    if (name && name.includes(q)) matched.add(String(n.id));
  }
  const visible = new Set(matched);
  for (const mid of matched) {
    let cur = byId.get(mid);
    let guard = 0;
    while (cur && cur.parentId != null && guard++ < 8192) {
      const pid = String(cur.parentId);
      if (visible.has(pid)) break;
      visible.add(pid);
      cur = byId.get(pid);
    }
  }
  if (rootId != null) visible.add(String(rootId));
  return { matched, visible };
}

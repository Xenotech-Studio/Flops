/**
 * Pure data helpers and single-pass index for CowriterFlowDocTreeSidebar.
 *
 * Indexing `flat` once per tree snapshot avoids O(N) full-array scans and
 * repeated sibling sorting on every expanded parent and rendered row.
 */

const EMPTY_NODES = Object.freeze([]);
const EMPTY_SET = Object.freeze(new Set());

export const FLOPS_DRAFTS_SECTION_TITLE = "Flops草稿区";
export const CURRENT_SESSION_DRAFTS_FOLDER_TITLE = "本对话草稿区";
export const DRAFT_ROOT_FOLDER_NAME = "tmp";
export const SESSION_DRAFT_PREFIX = "session-drafts-";
export const FALLBACK_DRAFT_CONVERSATION_TITLE = "未命名对话";
export const CURRENT_DRAFT_CONVERSATION_TITLE = "当前对话";

export function sanitizeDraftConversationTitle(raw, sessionId = "") {
  if (typeof raw !== "string") return "";
  const s = raw.trim();
  if (!s) return "";
  const lower = s.toLowerCase();
  if (lower.startsWith("[encrypted")) return "";
  if (s === "（加密对话）" || s === "(加密对话)") return "";
  if (s.startsWith(SESSION_DRAFT_PREFIX)) return "";
  if (sessionId) {
    const sid = String(sessionId).trim();
    if (s === sid || s === `对话 · ${sid.slice(0, 8)}`) return "";
  }
  return s;
}

function disambiguateDraftGroupLabels(groups) {
  const reserved = new Set(groups.map((g) => g.label));
  const claimed = new Set();
  const nextIdxByBase = new Map();
  for (const g of groups) {
    const base = g.label;
    if (!claimed.has(base)) {
      claimed.add(base);
      continue;
    }
    let n = nextIdxByBase.get(base) || 2;
    let candidate = `${base} (${n})`;
    while (claimed.has(candidate) || reserved.has(candidate)) {
      n += 1;
      candidate = `${base} (${n})`;
    }
    nextIdxByBase.set(base, n + 1);
    claimed.add(candidate);
    g.label = candidate;
  }
}

export function itemLabel(item) {
  if (!item || typeof item !== "object") return "";
  const raw = item.name ?? item.title ?? item.display_name ?? item.label;
  if (raw == null) return String(item.id || "");
  const s = String(raw).trim();
  return s || String(item.id || "");
}

function getNodeMeta(node) {
  return node && typeof node.meta === "object" && node.meta !== null ? node.meta : null;
}

export function extractSessionDraftId(node) {
  if (!node || typeof node !== "object" || node.type !== "folder") return "";
  const meta = getNodeMeta(node);
  const ds = meta?._draftSection && typeof meta._draftSection === "object" ? meta._draftSection : null;
  if (ds?.role === "session" && typeof ds.sessionId === "string" && ds.sessionId.trim()) {
    return ds.sessionId.trim();
  }
  const rawName = String(node.name ?? "").trim();
  const metaSid = typeof meta?.sessionId === "string" ? meta.sessionId.trim() : "";
  if (meta?.systemRole === "session_draft_area" && metaSid) return metaSid;
  if (rawName.startsWith(SESSION_DRAFT_PREFIX)) {
    const rest = rawName.slice(SESSION_DRAFT_PREFIX.length).trim();
    if (rest) return rest;
  }
  return "";
}

function isDraftRootNode(node, rootId, index) {
  if (!node || typeof node !== "object" || node.type !== "folder") return false;
  if (rootId != null && !idEq(node.parentId, rootId)) return false;
  const meta = getNodeMeta(node);
  const ds = meta?._draftSection && typeof meta._draftSection === "object" ? meta._draftSection : null;
  if (ds?.role === "root") return true;
  if (meta?.systemRole === "session_drafts_root") return true;
  if (String(node.name ?? "").trim() !== DRAFT_ROOT_FOLDER_NAME) return false;
  const kids = getSortedChildren(index, node.id);
  // 空的普通用户 /tmp 目录（无 systemRole 且无 session-drafts-* 子目录）必须保留在正常目录中，不得误判隐藏
  return kids.some((ch) => Boolean(extractSessionDraftId(ch)));
}

function lookupConversationTitle(conversationTitleById, sessionId) {
  if (!conversationTitleById || !sessionId) return "";
  if (conversationTitleById instanceof Map) {
    const v = conversationTitleById.get(sessionId);
    return typeof v === "string" ? v.trim() : "";
  }
  if (typeof conversationTitleById === "object") {
    const v = conversationTitleById[sessionId];
    return typeof v === "string" ? v.trim() : "";
  }
  return "";
}

function countDescendantItems(index, folderIds) {
  let count = 0;
  const seen = new Set();
  const stack = [];
  for (const fid of folderIds) {
    const kids = getSortedChildren(index, fid);
    for (let i = 0; i < kids.length; i++) stack.push(kids[i]);
  }
  while (stack.length) {
    const cur = stack.pop();
    if (!cur || cur.id == null) continue;
    const sid = String(cur.id);
    if (seen.has(sid)) continue;
    seen.add(sid);
    count += 1;
    const kids = getSortedChildren(index, cur.id);
    for (let i = 0; i < kids.length; i++) stack.push(kids[i]);
  }
  return count;
}

/**
 * Partition FlowDoc flat tree into:
 * - Normal user directory (by excluding `hiddenInMainTreeIds` — pure `/tmp` drafts root & `session-drafts-*`)
 * - Independent bottom 「Flops草稿区」 section grouped by conversation (`groups`)
 *
 * Perspectives:
 * - `mode === "session"` (Chat sidebar): `showSection` is true ONLY when accessible draft items exist (`totalItems > 0`).
 * - `mode === "all"` (Standalone FlowDoc & Desktop Docs mode): `showSection` is ALWAYS true (collapsed by default in UI).
 */
export function partitionFlowDocDrafts(flatOrIndex, rootId, options = {}) {
  const index = Array.isArray(flatOrIndex) ? buildFlowDocTreeIndex(flatOrIndex) : flatOrIndex;
  const mode = options.mode === "all" ? "all" : "session";
  const currentCid = String(options.currentConversationId || "").trim();
  const titleLookup = options.conversationTitleById || null;

  const hiddenInMainTreeIds = new Set();
  const protectedContainerIds = new Set();
  const draftNodeIds = new Set();
  const readOnlyNodeIds = new Set();
  const sessionFolderMap = new Map();

  if (!index?.byId || !index.byId.size) {
    return {
      mode,
      showSection: mode === "all",
      groups: [],
      currentGroup: null,
      otherGroups: [],
      totalItems: 0,
      hiddenInMainTreeIds,
      protectedContainerIds,
      draftNodeIds,
      readOnlyNodeIds,
    };
  }

  for (const node of index.byId.values()) {
    if (isDraftRootNode(node, rootId, index)) {
      const nid = String(node.id);
      protectedContainerIds.add(nid);
      const kids = getSortedChildren(index, node.id);
      const meta = getNodeMeta(node);
      const explicitLegacy = Boolean(meta?._draftSection?.hasLegacyFormalChildren);
      const hasNonDraftChild = explicitLegacy || kids.some((ch) => !extractSessionDraftId(ch));
      if (!hasNonDraftChild) {
        hiddenInMainTreeIds.add(nid);
      }
    }
    const sid = extractSessionDraftId(node);
    if (sid) {
      const nid = String(node.id);
      hiddenInMainTreeIds.add(nid);
      protectedContainerIds.add(nid);
      draftNodeIds.add(nid);
      let entry = sessionFolderMap.get(sid);
      if (!entry) {
        entry = { sessionId: sid, folderNodes: [] };
        sessionFolderMap.set(sid, entry);
      }
      entry.folderNodes.push(node);
    }
  }

  const groups = [];
  let totalItems = 0;

  for (const { sessionId, folderNodes } of sessionFolderMap.values()) {
    // Stable canonical folder first
    folderNodes.sort((a, b) => (a.createdAt || 0) - (b.createdAt || 0));
    const folderIds = folderNodes.map((n) => String(n.id));
    const directChildren = [];
    const seenChild = new Set();
    for (const fnode of folderNodes) {
      const kids = getSortedChildren(index, fnode.id);
      for (const ch of kids) {
        const chId = String(ch.id);
        if (seenChild.has(chId)) continue;
        seenChild.add(chId);
        directChildren.push(ch);
      }
    }

    // Collect every descendant ID inside this session's drafts for active-doc reveal & lookup
    const groupDescendantIds = [];
    const stack = [...directChildren];
    while (stack.length) {
      const cur = stack.pop();
      if (!cur || cur.id == null) continue;
      const cid = String(cur.id);
      if (draftNodeIds.has(cid)) continue;
      draftNodeIds.add(cid);
      groupDescendantIds.push(cid);
      const kids = getSortedChildren(index, cur.id);
      for (let i = 0; i < kids.length; i++) stack.push(kids[i]);
    }

    // Missing conversation context in chat mode: strictly fail-closed and hide ALL drafts!
    if (mode === "session" && !currentCid) continue;

    const itemCount = countDescendantItems(index, folderIds);
    if (itemCount === 0) continue;
    totalItems += itemCount;

    const primary = folderNodes[0];
    const ds = getNodeMeta(primary)?._draftSection || null;
    const isCurrent = mode === "session" && (Boolean(ds?.isCurrent) || (Boolean(currentCid) && sessionId === currentCid));
    const readOnly = mode === "session" ? (typeof ds?.readOnly === "boolean" ? ds.readOnly : !isCurrent) : false;
    if (readOnly) {
      for (const did of groupDescendantIds) readOnlyNodeIds.add(did);
    }

    const clientTitle = sanitizeDraftConversationTitle(
      lookupConversationTitle(titleLookup, sessionId),
      sessionId,
    );
    const serverTitle = sanitizeDraftConversationTitle(ds?.conversationTitle, sessionId);
    const resolvedTitle = mode === "session" ? serverTitle || clientTitle : clientTitle || serverTitle;
    const label = resolvedTitle || (isCurrent ? CURRENT_DRAFT_CONVERSATION_TITLE : FALLBACK_DRAFT_CONVERSATION_TITLE);

    let latestTs = primary.updatedAt || primary.createdAt || 0;
    for (const ch of directChildren) {
      const ts = ch.updatedAt || ch.createdAt || 0;
      if (ts > latestTs) latestTs = ts;
    }

    groups.push({
      sessionId,
      folderId: folderIds[0],
      folderIds,
      label,
      isCurrent,
      readOnly,
      itemCount,
      directChildren,
      latestTs,
    });
  }

  groups.sort((a, b) => {
    if (a.isCurrent !== b.isCurrent) return a.isCurrent ? -1 : 1;
    if (a.latestTs !== b.latestTs) return b.latestTs - a.latestTs;
    return a.sessionId.localeCompare(b.sessionId);
  });
  disambiguateDraftGroupLabels(groups);

  const currentGroup = mode === "session" ? groups.find((g) => g.isCurrent) || null : null;
  const otherGroups = mode === "session" ? groups.filter((g) => !g.isCurrent) : groups;

  return {
    mode,
    showSection: mode === "all" ? true : totalItems > 0,
    groups,
    currentGroup,
    otherGroups,
    totalItems,
    hiddenInMainTreeIds,
    protectedContainerIds,
    draftNodeIds,
    readOnlyNodeIds,
  };
}

/**
 * Strip all draft root/container and draft descendant nodes from a flat tree snapshot.
 * Used on conversation switches and chat-mode load errors so stale drafts can never flash or linger.
 */
export function stripDraftNodesFromCachedFlat(flat, rootId) {
  if (!Array.isArray(flat) || !flat.length) return [];
  const index = buildFlowDocTreeIndex(flat);
  const part = partitionFlowDocDrafts(index, rootId, { mode: "all" });
  if (!part.hiddenInMainTreeIds.size && !part.draftNodeIds.size) return flat;
  return flat.filter((n) => {
    if (!n || n.id == null) return false;
    const nid = String(n.id);
    return !part.hiddenInMainTreeIds.has(nid) && !part.draftNodeIds.has(nid);
  });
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

export function getVisibleChildren(index, parentId, visibleIds, excludeIds = null) {
  const all = getSortedChildren(index, parentId);
  if (!all.length) return all;
  if (!visibleIds && (!excludeIds || !excludeIds.size)) return all;
  return all.filter((n) => {
    const sid = String(n.id);
    if (excludeIds && excludeIds.has(sid)) return false;
    if (visibleIds && !visibleIds.has(sid)) return false;
    return true;
  });
}

export function treeNodeHasChildren(index, nodeId, excludeIds = null) {
  const all = getSortedChildren(index, nodeId);
  if (!all.length) return false;
  if (!excludeIds || !excludeIds.size) return true;
  return all.some((n) => !excludeIds.has(String(n.id)));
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
export function computeFilterSets(index, flat, rootId, query, draftPartition = null) {
  const q = String(query || "").trim().toLowerCase();
  if (!q || !Array.isArray(flat) || !flat.length) return null;
  const byId = index?.byId || buildFlowDocTreeIndex(flat).byId;
  const matched = new Set();
  const hideAllDrafts = Boolean(draftPartition && draftPartition.mode === "session" && !draftPartition.showSection);
  for (let i = 0; i < flat.length; i++) {
    const n = flat[i];
    if (!n) continue;
    const nid = String(n.id);
    if (draftPartition?.protectedContainerIds?.has(nid)) continue;
    if (hideAllDrafts && draftPartition?.draftNodeIds?.has(nid)) continue;
    const name = itemLabel(n).toLowerCase();
    if (name && name.includes(q)) matched.add(nid);
  }
  // If a draft conversation group title (or 「本对话草稿区」 in chat session mode) matches the query, include its children
  const matchedDraftGroups = new Set();
  if (draftPartition?.groups?.length) {
    for (const g of draftPartition.groups) {
      const folderAliasMatch =
        draftPartition.mode === "session" &&
        g.isCurrent &&
        CURRENT_SESSION_DRAFTS_FOLDER_TITLE.toLowerCase().includes(q);
      if (
        folderAliasMatch ||
        String(g.label || "").toLowerCase().includes(q) ||
        String(g.sessionId || "").toLowerCase().includes(q)
      ) {
        matchedDraftGroups.add(g.sessionId);
        for (const ch of g.directChildren) matched.add(String(ch.id));
      }
    }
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
  return { matched, visible, matchedDraftGroups };
}

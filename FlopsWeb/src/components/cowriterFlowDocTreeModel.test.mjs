import assert from "node:assert/strict";
import test from "node:test";

import {
  CURRENT_SESSION_DRAFTS_FOLDER_TITLE,
  FLOPS_DRAFTS_SECTION_TITLE,
  ancestorFolderIdsToReveal,
  buildFlowDocTreeIndex,
  buildSubtreeContainsOpenDocLookup,
  computeFilterSets,
  getSortedChildren,
  getVisibleChildren,
  idEq,
  itemLabel,
  partitionFlowDocDrafts,
  shouldShowOpenDotMarker,
  sortSiblings,
  treeNodeHasChildren,
} from "./cowriterFlowDocTreeModel.js";

/** Reference pre-optimization traversal matching original CowriterFlowDocTreeSidebar.jsx */
function legacyTraverse(tree, parentId, depth, expanded, subtreeContainsOpenDoc, visibleIds, out = []) {
  const parentNode = tree.find((n) => String(n.id) === String(parentId));
  const all = sortSiblings(tree.filter((n) => n.parentId == parentId), parentNode);
  const children = visibleIds ? all.filter((n) => visibleIds.has(String(n.id))) : all;
  for (const node of children) {
    const sid = String(node.id);
    const hasKids = tree.some((n) => n.parentId == node.id);
    const open = expanded.has(sid);
    let dotEligible = false;
    if (subtreeContainsOpenDoc.get(sid) === true) {
      if (!open) {
        dotEligible = true;
      } else {
        const sub = sortSiblings(tree.filter((n) => n.parentId == node.id), node);
        dotEligible = !sub.some((ch) => subtreeContainsOpenDoc.get(String(ch.id)) === true);
      }
    }
    out.push({ id: sid, depth, hasKids, dotEligible, label: itemLabel(node) });
    if (hasKids && open) {
      legacyTraverse(tree, node.id, depth + 1, expanded, subtreeContainsOpenDoc, visibleIds, out);
    }
  }
  return out;
}

function indexedTraverse(index, parentId, depth, expanded, subtreeContainsOpenDoc, visibleIds, out = []) {
  const children = getVisibleChildren(index, parentId, visibleIds);
  for (const node of children) {
    const sid = String(node.id);
    const hasKids = treeNodeHasChildren(index, node.id);
    const open = expanded.has(sid);
    const dotEligible = shouldShowOpenDotMarker(index, node, expanded, subtreeContainsOpenDoc);
    out.push({ id: sid, depth, hasKids, dotEligible, label: itemLabel(node) });
    if (hasKids && open) {
      indexedTraverse(index, node.id, depth + 1, expanded, subtreeContainsOpenDoc, visibleIds, out);
    }
  }
  return out;
}

test("sorts siblings by explicit parent.children order then createdAt fallback", () => {
  const flat = [
    { id: "root", type: "folder", parentId: null, name: "Root", children: ["c", "a"] },
    { id: "a", type: "document", parentId: "root", name: "Doc A", createdAt: 300 },
    { id: "b", type: "document", parentId: "root", name: "Doc B", createdAt: 100 },
    { id: "c", type: "document", parentId: "root", name: "Doc C", createdAt: 200 },
    { id: "d", type: "document", parentId: "root", name: "Doc D", createdAt: 50 },
  ];
  const index = buildFlowDocTreeIndex(flat);
  const ordered = getSortedChildren(index, "root").map((n) => n.id);
  assert.deepEqual(ordered, ["c", "a", "d", "b"]);
  // Re-reading returns the exact same pre-sorted array instance (no re-sort)
  assert.equal(getSortedChildren(index, "root"), getSortedChildren(index, "root"));
});

test("preserves numeric/string ID equivalence and null/undefined parentId", () => {
  const flat = [
    { id: 1, type: "folder", parentId: undefined, name: "Root", children: ["3", 2] },
    { id: 2, type: "document", parentId: "1", name: "Second", createdAt: 10 },
    { id: "3", type: "document", parentId: 1, name: "First", createdAt: 20 },
    { id: 4, type: "document", parentId: "3", name: "ChildOf3", createdAt: 30 },
  ];
  const index = buildFlowDocTreeIndex(flat);
  assert.equal(idEq(1, "1"), true);
  assert.equal(idEq(null, undefined), true);
  assert.equal(idEq(null, "1"), false);
  assert.deepEqual(getSortedChildren(index, null).map((n) => String(n.id)), ["1"]);
  assert.deepEqual(getSortedChildren(index, "1").map((n) => String(n.id)), ["3", "2"]);
  assert.equal(treeNodeHasChildren(index, 3), true);
  assert.equal(treeNodeHasChildren(index, "2"), false);
  assert.deepEqual(ancestorFolderIdsToReveal(index, 1, 4).map(String), ["3"]);
});

test("preserves open-dot marker semantics across collapsed, expanded, and doc-with-children nodes", () => {
  const flat = [
    { id: "root", type: "folder", parentId: null, name: "Root" },
    { id: "f1", type: "folder", parentId: "root", name: "Folder 1", createdAt: 1 },
    { id: "d1", type: "document", parentId: "f1", name: "Parent Doc", createdAt: 2 },
    { id: "d2", type: "document", parentId: "d1", name: "Child Doc", createdAt: 3 },
    { id: "f2", type: "folder", parentId: "root", name: "Folder 2", createdAt: 4 },
    { id: "d3", type: "document", parentId: "f2", name: "Other Doc", createdAt: 5 },
  ];
  const index = buildFlowDocTreeIndex(flat);
  const openLookup = buildSubtreeContainsOpenDocLookup(index, "root", ["d2"]);

  // Collapsed f1 shows dot; expanded f1 delegates dot to collapsed d1; expanded d1 delegates to d2.
  const expRootOnly = new Set(["root"]);
  assert.equal(shouldShowOpenDotMarker(index, index.byId.get("f1"), expRootOnly, openLookup), true);
  assert.equal(shouldShowOpenDotMarker(index, index.byId.get("f2"), expRootOnly, openLookup), false);

  const expF1 = new Set(["root", "f1"]);
  assert.equal(shouldShowOpenDotMarker(index, index.byId.get("f1"), expF1, openLookup), false);
  assert.equal(shouldShowOpenDotMarker(index, index.byId.get("d1"), expF1, openLookup), true);

  const expAll = new Set(["root", "f1", "d1"]);
  assert.equal(shouldShowOpenDotMarker(index, index.byId.get("d1"), expAll, openLookup), false);
  assert.equal(shouldShowOpenDotMarker(index, index.byId.get("d2"), expAll, openLookup), true);
});

test("search filtering retains ancestor path, preserves order, and guards cycles", () => {
  const flat = [
    { id: "root", type: "folder", parentId: null, name: "Root", children: ["f2", "f1"] },
    { id: "f1", type: "folder", parentId: "root", name: "Alpha" },
    { id: "f2", type: "folder", parentId: "root", name: "Beta" },
    { id: "d1", type: "document", parentId: "f1", title: "Weekly Report" },
    { id: "d2", type: "document", parentId: "f2", label: "Budget" },
    // Malformed cycle outside root should never hang search or ancestor reveal
    { id: "cyc1", type: "folder", parentId: "cyc2", name: "Report Cycle 1" },
    { id: "cyc2", type: "folder", parentId: "cyc1", name: "Cycle 2" },
  ];
  const index = buildFlowDocTreeIndex(flat);
  assert.equal(computeFilterSets(index, flat, "root", "   "), null);

  const res = computeFilterSets(index, flat, "root", "report");
  assert.ok(res);
  assert.equal(res.matched.has("d1"), true);
  assert.equal(res.matched.has("cyc1"), true);
  assert.equal(res.visible.has("f1"), true);
  assert.equal(res.visible.has("root"), true);
  assert.equal(res.visible.has("f2"), false);

  assert.deepEqual(
    getVisibleChildren(index, "root", res.visible).map((n) => n.id),
    ["f1"],
  );
  // Cycle-safe ancestor reveal
  const cycAnc = ancestorFolderIdsToReveal(index, "root", "cyc1");
  assert.deepEqual(cycAnc, ["cyc2"]);
});

test("matches legacy full-scan traversal exactly on synthetic wide and deep trees", () => {
  // 1. Wide tree: root -> 10 folders x 30 docs
  const wide = [{ id: "root", type: "folder", parentId: null, name: "Root", children: [] }];
  const wideExpanded = new Set(["root"]);
  for (let f = 0; f < 10; f++) {
    const fid = `f-${f}`;
    wide[0].children.unshift(fid); // reverse explicit order
    const fNode = { id: fid, type: "folder", parentId: "root", name: `Folder ${f}`, createdAt: f, children: [] };
    wide.push(fNode);
    if (f % 2 === 0) wideExpanded.add(fid);
    for (let d = 0; d < 30; d++) {
      const did = `d-${f}-${d}`;
      if (d < 10) fNode.children.unshift(did);
      wide.push({ id: did, type: "document", parentId: fid, name: `Doc ${f}-${d}`, createdAt: 100 - d });
    }
  }
  const wideIndex = buildFlowDocTreeIndex(wide);
  const wideOpen = buildSubtreeContainsOpenDocLookup(wideIndex, "root", ["d-2-5", "d-5-1"]);
  const wideFilter = computeFilterSets(wideIndex, wide, "root", "Doc 4-1");

  assert.deepEqual(
    indexedTraverse(wideIndex, "root", 0, wideExpanded, wideOpen, null),
    legacyTraverse(wide, "root", 0, wideExpanded, wideOpen, null),
  );
  const wideSearchExp = new Set([...wideExpanded, ...wideFilter.visible]);
  assert.deepEqual(
    indexedTraverse(wideIndex, "root", 0, wideSearchExp, wideOpen, wideFilter.visible),
    legacyTraverse(wide, "root", 0, wideSearchExp, wideOpen, wideFilter.visible),
  );

  // 2. Deep tree: 60 levels deep with 2 siblings per level
  const deep = [{ id: "root", type: "folder", parentId: null, name: "Root" }];
  const deepExpanded = new Set(["root"]);
  let parent = "root";
  for (let lvl = 0; lvl < 60; lvl++) {
    const branch = `b-${lvl}`;
    const leaf = `l-${lvl}`;
    deep.push({ id: branch, type: "folder", parentId: parent, name: `Level ${lvl}`, createdAt: 2 });
    deep.push({ id: leaf, type: "document", parentId: parent, name: `Leaf ${lvl}`, createdAt: 1 });
    if (lvl < 55) deepExpanded.add(branch);
    parent = branch;
  }
  const deepIndex = buildFlowDocTreeIndex(deep);
  const deepOpen = buildSubtreeContainsOpenDocLookup(deepIndex, "root", ["l-58"]);
  assert.deepEqual(
    indexedTraverse(deepIndex, "root", 0, deepExpanded, deepOpen, null),
    legacyTraverse(deep, "root", 0, deepExpanded, deepOpen, null),
  );
});

test("partitions drafts out of normal directory into dedicated Flops草稿区 across both perspectives", () => {
  assert.equal(FLOPS_DRAFTS_SECTION_TITLE, "Flops草稿区");

  // 1) Pure /tmp with two session draft folders -> excluded from normal user tree, grouped by session
  const flat = [
    { id: "root", type: "folder", parentId: null, name: "Root" },
    { id: "formal_dir", type: "folder", parentId: "root", name: "项目文档", createdAt: 1 },
    { id: "formal_doc", type: "document", parentId: "root", name: "产品规划", createdAt: 2 },
    {
      id: "tmp_root",
      type: "folder",
      parentId: "root",
      name: "tmp",
      meta: { systemRole: "session_drafts_root", _draftSection: { role: "root", hasLegacyFormalChildren: false } },
    },
    {
      id: "sf_cur",
      type: "folder",
      parentId: "tmp_root",
      name: "session-drafts-conv_cur_1234",
      createdAt: 10,
      meta: {
        systemRole: "session_draft_area",
        sessionId: "conv_cur_1234",
        _draftSection: {
          role: "session",
          sessionId: "conv_cur_1234",
          isCurrent: true,
          readOnly: false,
          conversationTitle: "当前重构方案",
        },
      },
    },
    { id: "d_cur", type: "document", parentId: "sf_cur", name: "草稿笔记", createdAt: 11 },
    {
      id: "sf_other",
      type: "folder",
      parentId: "tmp_root",
      name: "session-drafts-conv_other_5678",
      createdAt: 20,
      meta: {
        systemRole: "session_draft_area",
        sessionId: "conv_other_5678",
        _draftSection: {
          role: "session",
          sessionId: "conv_other_5678",
          isCurrent: false,
          readOnly: true,
          conversationTitle: "授权对话B",
        },
      },
    },
    { id: "d_other", type: "document", parentId: "sf_other", name: "外部参考稿", createdAt: 21 },
  ];
  const index = buildFlowDocTreeIndex(flat);

  // itemLabel keeps original node names (replaces old inline 对话草稿箱 renaming)
  assert.equal(itemLabel(index.byId.get("tmp_root")), "tmp");
  assert.equal(itemLabel(index.byId.get("sf_cur")), "session-drafts-conv_cur_1234");

  // Perspective A (Chat mode): shows section because drafts exist, current session first, other marked readOnly
  const chatPart = partitionFlowDocDrafts(index, "root", {
    mode: "session",
    currentConversationId: "conv_cur_1234",
  });
  assert.equal(chatPart.showSection, true);
  assert.equal(chatPart.totalItems, 2);
  assert.deepEqual(
    getVisibleChildren(index, "root", null, chatPart.hiddenInMainTreeIds).map((n) => n.id),
    ["formal_dir", "formal_doc"],
  );
  assert.equal(chatPart.groups.length, 2);
  assert.equal(chatPart.groups[0].sessionId, "conv_cur_1234");
  assert.equal(chatPart.groups[0].isCurrent, true);
  assert.equal(chatPart.groups[0].readOnly, false);
  assert.equal(chatPart.groups[0].label, "当前重构方案");
  assert.equal(chatPart.groups[1].sessionId, "conv_other_5678");
  assert.equal(chatPart.groups[1].isCurrent, false);
  assert.equal(chatPart.groups[1].readOnly, true);
  assert.equal(chatPart.groups[1].label, "授权对话B");
  assert.equal(chatPart.readOnlyNodeIds.has("d_other"), true);
  assert.equal(chatPart.readOnlyNodeIds.has("d_cur"), false);

  // Perspective B (Docs mode) allows managing user's own draft docs (readOnlyNodeIds is empty)
  const docsAllPart = partitionFlowDocDrafts(index, "root", { mode: "all" });
  assert.equal(docsAllPart.readOnlyNodeIds.size, 0);

  // Empty ordinary user /tmp (NO systemRole and NO session-drafts-* children) must remain visible in normal tree!
  const plainTmpFlat = [
    { id: "root", type: "folder", parentId: null, name: "Root" },
    { id: "ordinary_tmp", type: "folder", parentId: "root", name: "tmp" },
    { id: "formal_doc", type: "document", parentId: "root", name: "产品规划" },
  ];
  const plainTmpIdx = buildFlowDocTreeIndex(plainTmpFlat);
  const plainTmpPart = partitionFlowDocDrafts(plainTmpIdx, "root", {
    mode: "session",
    currentConversationId: "conv_cur_1234",
  });
  assert.equal(plainTmpPart.hiddenInMainTreeIds.has("ordinary_tmp"), false);
  assert.equal(plainTmpPart.protectedContainerIds.has("ordinary_tmp"), false);
  assert.equal(plainTmpPart.showSection, false);
  assert.deepEqual(
    getVisibleChildren(plainTmpIdx, "root", null, plainTmpPart.hiddenInMainTreeIds).map((n) => n.id),
    ["ordinary_tmp", "formal_doc"],
  );

  // Perspective A (Chat mode) with missing conversationId -> fail-closed, hide ALL drafts & block draft search!
  const noCtxChat = partitionFlowDocDrafts(index, "root", {
    mode: "session",
    currentConversationId: "",
  });
  assert.equal(noCtxChat.showSection, false);
  assert.equal(noCtxChat.totalItems, 0);
  assert.equal(noCtxChat.groups.length, 0);
  assert.deepEqual(
    getVisibleChildren(index, "root", null, noCtxChat.hiddenInMainTreeIds).map((n) => n.id),
    ["formal_dir", "formal_doc"],
  );
  const noCtxSearch = computeFilterSets(index, flat, "root", "草稿", noCtxChat);
  assert.equal(noCtxSearch.matched.size, 0);

  // Perspective A (Chat mode) with NO accessible drafts -> entire section hidden!
  const emptyFlat = [
    { id: "root", type: "folder", parentId: null, name: "Root" },
    { id: "formal_doc", type: "document", parentId: "root", name: "产品规划", createdAt: 2 },
    { id: "tmp_root", type: "folder", parentId: "root", name: "tmp", meta: { systemRole: "session_drafts_root" } },
    { id: "sf_empty", type: "folder", parentId: "tmp_root", name: "session-drafts-conv_empty" },
  ];
  const emptyIdx = buildFlowDocTreeIndex(emptyFlat);
  const emptyChat = partitionFlowDocDrafts(emptyIdx, "root", {
    mode: "session",
    currentConversationId: "conv_empty",
  });
  assert.equal(emptyChat.showSection, false);
  assert.equal(emptyChat.totalItems, 0);
  assert.deepEqual(
    getVisibleChildren(emptyIdx, "root", null, emptyChat.hiddenInMainTreeIds).map((n) => n.id),
    ["formal_doc"],
  );

  // Perspective B (Docs / Standalone mode) even when empty -> section STILL shown (collapsed by default in UI)
  const emptyDocs = partitionFlowDocDrafts(emptyIdx, "root", { mode: "all" });
  assert.equal(emptyDocs.showSection, true);
  assert.equal(emptyDocs.groups.length, 0);

  // Legacy user /tmp containing BOTH a formal doc and session-drafts-* -> /tmp stays in main tree with formal doc, while session-drafts-* moves to Flops草稿区
  const mixedFlat = [
    { id: "root", type: "folder", parentId: null, name: "Root" },
    { id: "tmp_legacy", type: "folder", parentId: "root", name: "tmp" },
    { id: "legacy_doc", type: "document", parentId: "tmp_legacy", name: "我的旧临时表" },
    { id: "sf_m", type: "folder", parentId: "tmp_legacy", name: "session-drafts-sess_mix" },
    { id: "draft_m", type: "document", parentId: "sf_m", name: "会话草稿" },
  ];
  const mixedIdx = buildFlowDocTreeIndex(mixedFlat);
  const mixedPart = partitionFlowDocDrafts(mixedIdx, "root", { mode: "all" });
  assert.equal(mixedPart.hiddenInMainTreeIds.has("tmp_legacy"), false);
  assert.equal(mixedPart.hiddenInMainTreeIds.has("sf_m"), true);
  assert.deepEqual(
    getVisibleChildren(mixedIdx, "tmp_legacy", null, mixedPart.hiddenInMainTreeIds).map((n) => n.id),
    ["legacy_doc"],
  );
  assert.equal(mixedPart.groups.length, 1);
  assert.equal(mixedPart.groups[0].directChildren[0].id, "draft_m");
  assert.equal(mixedPart.groups[0].label, "未命名对话");
  assert.doesNotMatch(mixedPart.groups[0].label, /sess_mix/);
});

test("draft group labels show readable conversation titles, fall back to 未命名对话 without leaking IDs, and disambiguate duplicates", () => {
  const flat = [
    { id: "root", type: "folder", parentId: null, name: "Root" },
    { id: "tmp", type: "folder", parentId: "root", name: "tmp", meta: { systemRole: "session_drafts_root" } },
    {
      id: "sf_1",
      type: "folder",
      parentId: "tmp",
      name: "session-drafts-aaaa1111bbbb",
      createdAt: 100,
      meta: { systemRole: "session_draft_area", sessionId: "aaaa1111bbbb" },
    },
    { id: "d1", type: "document", parentId: "sf_1", name: "文档1", updatedAt: 500 },
    {
      id: "sf_2",
      type: "folder",
      parentId: "tmp",
      name: "session-drafts-cccc2222dddd",
      createdAt: 90,
      meta: {
        systemRole: "session_draft_area",
        sessionId: "cccc2222dddd",
        _draftSection: { role: "session", sessionId: "cccc2222dddd", conversationTitle: "[encrypted title]" },
      },
    },
    { id: "d2", type: "document", parentId: "sf_2", name: "文档2", updatedAt: 400 },
    {
      id: "sf_3",
      type: "folder",
      parentId: "tmp",
      name: "session-drafts-eeee3333ffff",
      createdAt: 80,
      meta: { systemRole: "session_draft_area", sessionId: "eeee3333ffff" },
    },
    { id: "d3", type: "document", parentId: "sf_3", name: "文档3", updatedAt: 300 },
    {
      id: "sf_4",
      type: "folder",
      parentId: "tmp",
      name: "session-drafts-999944448888",
      createdAt: 70,
      meta: { systemRole: "session_draft_area", sessionId: "999944448888" },
    },
    { id: "d4", type: "document", parentId: "sf_4", name: "文档4", updatedAt: 200 },
  ];
  const idx = buildFlowDocTreeIndex(flat);
  const titleMap = new Map([
    ["aaaa1111bbbb", "周报整理"],
    ["eeee3333ffff", "周报整理"],
  ]);
  const res = partitionFlowDocDrafts(idx, "root", { mode: "all", conversationTitleById: titleMap });
  assert.deepEqual(
    res.groups.map((g) => g.label),
    ["周报整理", "未命名对话", "周报整理 (2)", "未命名对话 (2)"],
  );
  for (const g of res.groups) {
    assert.doesNotMatch(g.label, /aaaa1111|cccc2222|eeee3333|99994444|session-drafts|encrypted/i);
  }
});

test("partitionFlowDocDrafts prevents duplicate collision with literal '周报 (2)' and strips short-ID legacy labels", () => {
  const flat = [
    { id: "root", type: "folder", parentId: null, name: "Root" },
    { id: "tmp", type: "folder", parentId: "root", name: "tmp", meta: { systemRole: "session_drafts_root" } },
    { id: "sf_1", type: "folder", parentId: "tmp", name: "session-drafts-s1", meta: { systemRole: "session_draft_area", sessionId: "s1" } },
    { id: "d1", type: "document", parentId: "sf_1", name: "稿1", updatedAt: 400 },
    { id: "sf_2", type: "folder", parentId: "tmp", name: "session-drafts-s2", meta: { systemRole: "session_draft_area", sessionId: "s2" } },
    { id: "d2", type: "document", parentId: "sf_2", name: "稿2", updatedAt: 300 },
    { id: "sf_3", type: "folder", parentId: "tmp", name: "session-drafts-s3", meta: { systemRole: "session_draft_area", sessionId: "s3" } },
    { id: "d3", type: "document", parentId: "sf_3", name: "稿3", updatedAt: 200 },
    {
      id: "sf_short",
      type: "folder",
      parentId: "tmp",
      name: "session-drafts-abc",
      meta: { systemRole: "session_draft_area", sessionId: "abc", _draftSection: { role: "session", sessionId: "abc", conversationTitle: "对话 · abc" } },
    },
    { id: "d4", type: "document", parentId: "sf_short", name: "稿4", updatedAt: 100 },
  ];
  const idx = buildFlowDocTreeIndex(flat);
  const res = partitionFlowDocDrafts(idx, "root", {
    mode: "all",
    conversationTitleById: new Map([
      ["s1", "周报"],
      ["s2", "周报"],
      ["s3", "周报 (2)"],
    ]),
  });
  assert.deepEqual(res.groups.map((g) => g.label), ["周报", "周报 (3)", "周报 (2)", "未命名对话"]);
  assert.equal(new Set(res.groups.map((g) => g.label)).size, res.groups.length);
});

test("Web Chat.jsx decrypts ciphertext sidebar snapshot via decryptConvListTitles and listens to KCONV_CACHE_UPDATED_EVENT", async () => {
  const fs = await import("node:fs");
  const path = await import("node:path");
  const { fileURLToPath } = await import("node:url");
  const dir = path.dirname(fileURLToPath(import.meta.url));
  const chatSrc = fs.readFileSync(path.join(dir, "../pages/Chat.jsx"), "utf8");
  assert.match(chatSrc, /decryptConvListTitles\s*\(\s*rawList\s*\)/);
  assert.match(chatSrc, /KCONV_CACHE_UPDATED_EVENT/);

  // Real AES-GCM ciphertext snapshot -> decryptConvListTitles -> partitionFlowDocDrafts
  const {
    bytesToBase64,
    clearCachedKConv,
    encryptTitleWithKConv,
    generateKConvAndBlob,
  } = await import("../flops-chat-ui/crypto/index.js");
  const { decryptConvListTitles } = await import("../utils/convTitleDecrypt.js");

  clearCachedKConv();
  const kUser = new Uint8Array(32);
  for (let i = 0; i < 32; i += 1) kUser[i] = (i * 13 + 5) & 0xff;
  const { kConvBytes, kConvBlobB64 } = generateKConvAndBlob(kUser);
  const ct = encryptTitleWithKConv("Web加密草稿标题", kConvBytes);

  const prevWindow = globalThis.window;
  try {
    globalThis.window = {
      localStorage: {
        getItem: (k) => (k === "flops_kUser" ? bytesToBase64(kUser) : null),
      },
    };
    const rawSnapshot = [
      {
        id: "web_enc_1",
        title: "[encrypted title]",
        encrypted: true,
        title_ciphertext: ct,
        k_conv_blob: kConvBlobB64,
      },
    ];
    const decrypted = decryptConvListTitles(rawSnapshot);
    const titleMap = new Map();
    for (const item of decrypted) {
      if (!item.locked_reason && item.title) titleMap.set(item.id, item.title);
    }
    const flat = [
      { id: "root", type: "folder", parentId: null, name: "Root" },
      { id: "tmp", type: "folder", parentId: "root", name: "tmp", meta: { systemRole: "session_drafts_root" } },
      { id: "sf_1", type: "folder", parentId: "tmp", name: "session-drafts-web_enc_1", meta: { systemRole: "session_draft_area", sessionId: "web_enc_1" } },
      { id: "d1", type: "document", parentId: "sf_1", name: "草稿1", updatedAt: 100 },
    ];
    const res = partitionFlowDocDrafts(buildFlowDocTreeIndex(flat), "root", {
      mode: "all",
      conversationTitleById: titleMap,
    });
    assert.deepEqual(res.groups.map((g) => g.label), ["Web加密草稿标题"]);
  } finally {
    clearCachedKConv();
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
});

test("Chat sidebar session mode separates single-level current folder (本对话草稿区) from independent read-only cross-session drafts while Docs mode stays unchanged", async () => {
  assert.equal(CURRENT_SESSION_DRAFTS_FOLDER_TITLE, "本对话草稿区");
  assert.equal(FLOPS_DRAFTS_SECTION_TITLE, "Flops草稿区");

  const flat = [
    { id: "root", type: "folder", parentId: null, name: "Root" },
    { id: "formal_doc", type: "document", parentId: "root", name: "正式文档", createdAt: 1 },
    { id: "tmp", type: "folder", parentId: "root", name: "tmp", meta: { systemRole: "session_drafts_root" } },
    {
      id: "sf_cur",
      type: "folder",
      parentId: "tmp",
      name: "session-drafts-conv_cur",
      meta: {
        systemRole: "session_draft_area",
        sessionId: "conv_cur",
        _draftSection: { role: "session", sessionId: "conv_cur", isCurrent: true, readOnly: false, conversationTitle: "当前需求讨论" },
      },
    },
    { id: "d_cur_1", type: "document", parentId: "sf_cur", name: "网页原文草稿", updatedAt: 300 },
    {
      id: "sf_other",
      type: "folder",
      parentId: "tmp",
      name: "session-drafts-conv_other",
      meta: {
        systemRole: "session_draft_area",
        sessionId: "conv_other",
        _draftSection: { role: "session", sessionId: "conv_other", isCurrent: false, readOnly: true, conversationTitle: "竞品分析对话" },
      },
    },
    { id: "d_other_1", type: "document", parentId: "sf_other", name: "授权只读草稿", updatedAt: 200 },
  ];

  const idx = buildFlowDocTreeIndex(flat);
  const sessionPart = partitionFlowDocDrafts(idx, "root", {
    mode: "session",
    currentConversationId: "conv_cur",
  });
  assert.equal(sessionPart.showSection, true);
  assert.equal(sessionPart.currentGroup?.sessionId, "conv_cur");
  assert.equal(sessionPart.currentGroup?.isCurrent, true);
  assert.equal(sessionPart.currentGroup?.readOnly, false);
  assert.deepEqual(sessionPart.otherGroups.map((g) => g.sessionId), ["conv_other"]);
  assert.equal(sessionPart.otherGroups[0].readOnly, true);
  assert.equal(sessionPart.readOnlyNodeIds.has("d_other_1"), true);
  assert.equal(sessionPart.readOnlyNodeIds.has("d_cur_1"), false);

  // Searching 「本对话草稿区」 in chat session mode matches current session drafts only
  const searchCurrent = computeFilterSets(idx, flat, "root", "本对话草稿区", sessionPart);
  assert.equal(searchCurrent.matchedDraftGroups.has("conv_cur"), true);
  assert.equal(searchCurrent.matchedDraftGroups.has("conv_other"), false);
  assert.equal(searchCurrent.matched.has("d_cur_1"), true);
  assert.equal(searchCurrent.matched.has("d_other_1"), false);

  // When current conversation has no drafts of its own, only authorized cross-session drafts show independently
  const onlyOtherPart = partitionFlowDocDrafts(
    buildFlowDocTreeIndex(flat.filter((n) => n.id !== "sf_cur" && n.id !== "d_cur_1")),
    "root",
    { mode: "session", currentConversationId: "conv_cur" },
  );
  assert.equal(onlyOtherPart.showSection, true);
  assert.equal(onlyOtherPart.currentGroup, null);
  assert.deepEqual(onlyOtherPart.otherGroups.map((g) => g.sessionId), ["conv_other"]);

  // Docs perspective (mode: "all") remains completely unchanged
  const docsPart = partitionFlowDocDrafts(idx, "root", { mode: "all" });
  assert.equal(docsPart.showSection, true);
  assert.equal(docsPart.currentGroup, null);
  assert.equal(docsPart.otherGroups.length, 2);

  // Component wiring assertions in CowriterFlowDocTreeSidebar.jsx
  const fs = await import("node:fs");
  const path = await import("node:path");
  const { fileURLToPath } = await import("node:url");
  const dir = path.dirname(fileURLToPath(import.meta.url));
  const sidebarSrc = fs.readFileSync(path.join(dir, "CowriterFlowDocTreeSidebar.jsx"), "utf8");
  assert.match(sidebarSrc, /draftPartition\.mode === "session"/);
  assert.match(sidebarSrc, /data-draft-current-folder="true"/);
  assert.match(sidebarSrc, /CURRENT_SESSION_DRAFTS_FOLDER_TITLE/);
  assert.match(sidebarSrc, /data-draft-shared-readonly="true"/);
  assert.match(sidebarSrc, /data-draft-readonly-group="true"/);
  assert.match(sidebarSrc, /data-draft-revoke-btn="true"/);
  assert.match(sidebarSrc, /\/draft-visibility\//);
  assert.match(sidebarSrc, /FLOPS_DRAFTS_SECTION_TITLE/);

  const infoModalSrc = fs.readFileSync(path.join(dir, "ConversationInfoModal.jsx"), "utf8");
  assert.match(infoModalSrc, /ConversationDraftVisibility/);
  const visPanelSrc = fs.readFileSync(path.join(dir, "ConversationDraftVisibility.jsx"), "utf8");
  assert.match(visPanelSrc, /\/api\/conversations\/.*\/draft-visibility/);
  assert.match(visPanelSrc, /method:\s*'DELETE'/);
  assert.match(visPanelSrc, /method:\s*'POST'/);
});

test("CowriterFlowDocTreeSidebar renders lucide Inbox glyph for cooperateInbox node without altering folder/doc icons", async () => {
  const fs = await import("node:fs");
  const path = await import("node:path");
  const { fileURLToPath } = await import("node:url");
  const dir = path.dirname(fileURLToPath(import.meta.url));
  const sidebarSrc = fs.readFileSync(path.join(dir, "CowriterFlowDocTreeSidebar.jsx"), "utf8");

  assert.match(sidebarSrc, /import\s*\{[^}]*\bInbox\b[^}]*\}\s*from\s*"lucide-react"/);
  assert.match(sidebarSrc, /nodeType === "cooperateInbox"/);
  assert.match(sidebarSrc, /__flowdoc_coop_inbox__/);
  assert.match(sidebarSrc, /<Inbox size=\{14\} strokeWidth=\{2\} \/>/);
  assert.match(sidebarSrc, /<FlowDocTreeDocGlyph nodeType=\{node\.type\} nodeId=\{node\.id\} hasKids=\{hasKids\} branchOpen=\{open\} \/>/);
  assert.match(sidebarSrc, /<Folder size=\{14\} strokeWidth=\{2\} \/>/);
  assert.match(sidebarSrc, /<FileTextWithChildrenOpened size=\{14\} \/>/);
  assert.match(sidebarSrc, /<FileTextWithChildren size=\{14\} \/>/);
  assert.match(sidebarSrc, /<FlowDocFileTextIcon size=\{14\} \/>/);
});

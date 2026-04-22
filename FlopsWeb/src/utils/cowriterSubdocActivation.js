/**
 * CoWriter 打开文档：内嵌 subdoc 不单独占标签，应打开锚点并切换内嵌 tab。
 */

/** Agent 创建/删除/promote subdoc 后刷新 Paper 顶栏胶囊（与 FlowDoc FlopsFullChatPanel 一致） */
const FLOPS_SUBDOC_MUTATION_TOOLS = new Set([
  'doc_create_subdoc',
  'doc_paper_create_note_subdoc',
  'doc_paper_create_exp_subdoc',
  'doc_manage_subdoc',
]);

function parseToolResultObject(result) {
  if (result && typeof result === 'object' && !Array.isArray(result)) return result;
  if (typeof result === 'string') {
    try {
      const o = JSON.parse(result);
      if (o && typeof o === 'object' && !Array.isArray(o)) return o;
    } catch {
      /* ignore */
    }
  }
  return null;
}

/**
 * 工具成功返回后通知 CoWriter / FlowDoc 重新拉取锚点 meta.subdocs。
 * @param {string} toolName
 * @param {unknown} rawResult tool_result 里的 result（可能为 JSON 字符串）
 */
export function dispatchCowriterAnchorSubdocsRefreshForToolResult(toolName, rawResult) {
  const t = String(toolName || '').trim();
  if (!FLOPS_SUBDOC_MUTATION_TOOLS.has(t)) return;
  const result = parseToolResultObject(rawResult);
  if (!result || result.success !== true) return;
  const anchors = new Set();
  if (t === 'doc_create_subdoc' && result.parent_id) {
    anchors.add(String(result.parent_id).trim());
  }
  if (
    (t === 'doc_paper_create_note_subdoc' || t === 'doc_paper_create_exp_subdoc') &&
    result.parent_paper_id
  ) {
    anchors.add(String(result.parent_paper_id).trim());
  }
  if (t === 'doc_manage_subdoc' && result.anchor_id) {
    anchors.add(String(result.anchor_id).trim());
  }
  for (const aid of anchors) {
    if (!aid) continue;
    window.dispatchEvent(new CustomEvent('flowdocAnchorSubdocsRefresh', { detail: { anchorDocId: aid } }));
  }
}

export function flowdocTxItemBase(serverBaseUrl) {
  const s = String(serverBaseUrl || '').trim().replace(/\/$/, '');
  if (s) return `${s}/api/flowdoc/tx`;
  return '/api/flowdoc/tx';
}

/**
 * @returns {{ anchorDocId: string, embeddedSubdocId: string | null }}
 */
export async function resolveCowriterActivationTarget(docId, { getAuthHeaders, conversationId, serverBaseUrl = '' }) {
  const id = String(docId || '').trim();
  if (!id) return { anchorDocId: '', embeddedSubdocId: null };
  const base = flowdocTxItemBase(serverBaseUrl);
  const cid = String(conversationId || '').trim();
  const q = cid ? `?conversation_id=${encodeURIComponent(cid)}` : '';
  try {
    const headers = typeof getAuthHeaders === 'function' ? getAuthHeaders() : {};
    const res = await fetch(`${base}/item/${encodeURIComponent(id)}${q}`, { headers });
    const data = await res.json().catch(() => ({}));
    if (!data.ok || !data.item) {
      return { anchorDocId: id, embeddedSubdocId: null };
    }
    const m = data.item.meta && typeof data.item.meta === 'object' ? data.item.meta : {};
    const anchor = m.subdocOf != null ? String(m.subdocOf).trim() : '';
    if (anchor && anchor !== id) {
      return { anchorDocId: anchor, embeddedSubdocId: id };
    }
    return { anchorDocId: id, embeddedSubdocId: null };
  } catch {
    return { anchorDocId: id, embeddedSubdocId: null };
  }
}

/**
 * 将服务端 cowriter_layout 的 doc_ids / active_doc_id 规范为「仅锚点占标签 + 内嵌 tab 由 pending 切换」。
 * @returns {{ openDocIds: string[], activeDocId: string, embeddedSubdocId: string | null, focusDocId: string } | null}
 */
export async function resolveCowriterLayoutFromServerIds(rawDocIds, activeDocIdRaw, ctx) {
  const rawIds = Array.isArray(rawDocIds)
    ? [...new Set(rawDocIds.map((x) => String(x || '').trim()).filter(Boolean))]
    : [];
  const activeRaw = String(activeDocIdRaw || '').trim();
  let ids = [...rawIds];
  if (activeRaw && !ids.includes(activeRaw)) ids = [...ids, activeRaw];
  if (!ids.length) return null;

  const seenAnchors = new Set();
  const openDocIds = [];
  for (const id of ids) {
    const { anchorDocId } = await resolveCowriterActivationTarget(id, ctx);
    const a = String(anchorDocId || '').trim() || id;
    if (!seenAnchors.has(a)) {
      seenAnchors.add(a);
      openDocIds.push(a);
    }
  }

  const baseForActive = activeRaw || openDocIds[0] || '';
  const { anchorDocId, embeddedSubdocId } = await resolveCowriterActivationTarget(baseForActive, ctx);
  const activeDocId = String(anchorDocId || '').trim() || baseForActive;
  if (activeDocId && !seenAnchors.has(activeDocId)) {
    seenAnchors.add(activeDocId);
    openDocIds.push(activeDocId);
  }

  const focusDocId = activeRaw || activeDocId;
  return {
    openDocIds,
    activeDocId,
    embeddedSubdocId,
    focusDocId,
  };
}

import { fetchFlowdocTxItemGetJson, purgeFlowdocTxItem } from '../flowdoc/txItemSharedFetch.js';
import { purgeCowriterDocItemSnapshot } from '../flowdoc/cowriterDocItemSnapshot.js';
import { purgeFlowDocItemTitleCache } from '../flops-chat-ui/ToolBlock/useFlowDocItemTitle.js';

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
    // 工具是在服务端直接改的锚点 meta.subdocs，没经过本端任何写路径，8s 读缓存不会自动作废；
    // 不先 purge，下面派发的刷新事件里那次 getItem 就可能又拿回旧列表（新建的 subdoc 不显示）。
    // 与下方 dispatchDocTitleUpdatedForToolResult 同款处理。
    purgeFlowdocTxItem(aid);
    window.dispatchEvent(new CustomEvent('flowdocAnchorSubdocsRefresh', { detail: { anchorDocId: aid } }));
  }
}

/** doc_update_meta 等改标题工具：成功后清掉 tx/item 与 title 缓存 + 派发 docTitleUpdated。 */
const FLOPS_DOC_META_MUTATION_TOOLS = new Set(['doc_update_meta']);

/**
 * 工具改 meta（目前 title）成功后通知开着的 Cowriter / 聊天卡片更新标题。
 * 与 [[selectionInteraction]] 里人手改名走同一个 docTitleUpdated 事件，复用所有现成 listener。
 * @param {string} toolName
 * @param {unknown} rawResult tool_result 里的 result（可能为 JSON 字符串）
 */
export function dispatchDocTitleUpdatedForToolResult(toolName, rawResult) {
  const t = String(toolName || '').trim();
  if (!FLOPS_DOC_META_MUTATION_TOOLS.has(t)) return;
  const result = parseToolResultObject(rawResult);
  if (!result || result.success !== true) return;
  const changed = Array.isArray(result.changed_fields) ? result.changed_fields : [];
  if (!changed.includes('name')) return;
  const item = result.item && typeof result.item === 'object' ? result.item : null;
  const docId = item && item.id != null ? String(item.id).trim() : '';
  if (!docId) return;
  purgeFlowdocTxItem(docId);
  purgeFlowDocItemTitleCache(docId);
  purgeCowriterDocItemSnapshot(docId);
  window.dispatchEvent(new CustomEvent('docTitleUpdated', { detail: { docId } }));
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
    const data = await fetchFlowdocTxItemGetJson({
      baseUrl: base,
      itemId: id,
      conversationQuery: q,
      getAuthHeaders,
    });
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

/** 同一次 layout 解析内复用结果，避免对同一 doc id 重复请求 tx/item。 */
async function resolveCowriterActivationTargetCached(docId, ctx, cache) {
  const id = String(docId || '').trim();
  if (!id) return { anchorDocId: '', embeddedSubdocId: null };
  if (cache.has(id)) return cache.get(id);
  const r = await resolveCowriterActivationTarget(id, ctx);
  cache.set(id, r);
  return r;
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

  const activationCache = new Map();
  const seenAnchors = new Set();
  const openDocIds = [];
  for (const id of ids) {
    const { anchorDocId } = await resolveCowriterActivationTargetCached(id, ctx, activationCache);
    const a = String(anchorDocId || '').trim() || id;
    if (!seenAnchors.has(a)) {
      seenAnchors.add(a);
      openDocIds.push(a);
    }
  }

  const baseForActive = activeRaw || openDocIds[0] || '';
  const { anchorDocId, embeddedSubdocId } = await resolveCowriterActivationTargetCached(baseForActive, ctx, activationCache);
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

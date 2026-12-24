/**
 * 文档树客户端（与后端 /api/tree 契约一致）
 * Flops Cowriter 经 /api/flowdoc/tx 代理到 FlowDoc；可选 conversation_id 查询供服务端解析会话级 FlowDoc 鉴权。
 */
import { fetchFlowdocTxItemGetJson, purgeFlowdocTxItem } from './txItemSharedFetch.js'

export function getSubtreeFromFlatTree(flatTree, rootId) {
  const byId = new Map(flatTree.map((item) => [item.id, item]))
  const root = byId.get(rootId)
  if (!root) return []

  const resultIds = new Set([rootId])
  let frontier = root.children ? [...root.children] : []
  while (frontier.length) {
    const id = frontier.shift()
    if (resultIds.has(id)) continue
    resultIds.add(id)
    const node = byId.get(id)
    if (node?.children) frontier.push(...node.children)
  }

  return flatTree.filter((item) => resultIds.has(item.id))
}

function buildConvQs(getConversationId) {
  if (typeof getConversationId !== 'function') return ''
  const c = String(getConversationId() || '').trim()
  return c ? `?conversation_id=${encodeURIComponent(c)}` : ''
}

export function createDocTreeClient({ getAuthHeaders, baseUrl = '/api/tree', getConversationId, getKConvWire, treeScope } = {}) {
  const qs = () => buildConvQs(getConversationId)
  const treeQs = () => {
    const baseQs = qs()
    if (treeScope !== 'session') return baseQs
    return baseQs ? `${baseQs}&scope=session` : '?scope=session'
  }

  function getFetchOptions(overrides = {}) {
    return {
      ...overrides,
      headers: {
        'Content-Type': 'application/json',
        ...getAuthHeaders(),
        ...overrides.headers,
      },
    }
  }

  async function resolveKConvWireHeader() {
    if (typeof getKConvWire !== 'function') return {}
    try {
      const wire = await getKConvWire()
      if (typeof wire === 'string' && wire.trim()) {
        return { 'X-Flops-K-Conv-Wire': wire.trim() }
      }
    } catch {
      /* fail-closed: omit header on error */
    }
    return {}
  }

  async function getRootFolder() {
    const res = await fetch(`${baseUrl}/root${qs()}`, getFetchOptions())
    const data = await res.json()
    if (data.ok) return data.item
    throw new Error(data.error || 'Failed to get root folder')
  }

  async function getItem(itemId) {
    const iid = String(itemId ?? '').trim()
    if (!iid) throw new Error('Failed to get item')
    const data = await fetchFlowdocTxItemGetJson({
      baseUrl,
      itemId: iid,
      conversationQuery: qs(),
      getAuthHeaders,
    })
    if (data.ok) return data.item
    throw new Error(data.error || 'Failed to get item')
  }

  async function getTree() {
    const wireHdr = await resolveKConvWireHeader()
    const res = await fetch(`${baseUrl}/tree${treeQs()}`, getFetchOptions({ headers: wireHdr }))
    const data = await res.json()
    if (data.ok) return data.tree
    throw new Error(data.error || 'Failed to get tree')
  }

  async function getSubtreeFrom(rootId) {
    const tree = await getTree()
    return getSubtreeFromFlatTree(tree, rootId)
  }

  async function getChildren(itemId) {
    const tree = await getTree()
    const item = tree.find((i) => i.id === itemId)
    if (!item || !item.children) return []
    return item.children
      .map((cid) => tree.find((i) => i.id === cid))
      .filter(Boolean)
      .sort((a, b) => (a.createdAt || 0) - (b.createdAt || 0))
  }

  async function getRootDocs() {
    const root = await getRootFolder()
    const tree = await getTree()
    return tree
      .filter((item) => item.parentId === root.id && item.type === 'document')
      .sort((a, b) => (a.createdAt || 0) - (b.createdAt || 0))
  }

  async function createItem(name, type, parentId = null) {
    const res = await fetch(`${baseUrl}/item${qs()}`, getFetchOptions({
      method: 'POST',
      body: JSON.stringify({ name, type, parentId: parentId || null }),
    }))
    const data = await res.json()
    if (data.ok) return data.item
    throw new Error(data.error || 'Failed to create item')
  }

  async function updateItem(itemId, updates) {
    const res = await fetch(`${baseUrl}/item/${itemId}${qs()}`, getFetchOptions({
      method: 'PUT',
      body: JSON.stringify(updates),
    }))
    const data = await res.json()
    if (data.ok) {
      // getItem 有 8s 复用窗口：写完不作废，接下来的读改写会拿旧 JSON 把刚写的值覆盖回去。
      // meta.subdocs 尤其致命——它是锚点指向内嵌文档的唯一指针，覆盖即脱链。
      purgeFlowdocTxItem(itemId)
      return data.item
    }
    throw new Error(data.error || 'Failed to update item')
  }

  async function deleteItems(itemIds) {
    const ids = [...new Set(itemIds.map(String))];
    if (!ids.length) throw new Error('请选择要删除的项目');
    const res = await fetch(`${baseUrl}/items/batch-delete${qs()}`, getFetchOptions({
      method: 'POST', body: JSON.stringify({ item_ids: ids }),
    }));
    if (res.status === 404) throw new Error('批量删除服务暂不可用');
    const data = await res.json();
    if (!res.ok || data.success !== true) {
      const detail = data.error || data.message || data.detail;
      const message = typeof detail === 'string' ? detail : detail?.message || '批量删除失败';
      // A proxy timeout or storage recovery response does not imply rollback.
      throw new Error(res.status === 502 || res.status === 503
        ? `${message}；删除结果可能未完全确认，请刷新文档树核实后再操作`
        : message);
    }
    if (!Array.isArray(data.deleted_ids) || !Array.isArray(data.deleted_root_ids)) {
      throw new Error('批量删除响应缺少实际删除范围，请刷新文档树核实');
    }
    const deleted_ids = [...new Set(data.deleted_ids.map(String))];
    for (const id of deleted_ids) purgeFlowdocTxItem(id);
    return { ...data, deleted_ids, deleted_root_ids: data.deleted_root_ids.map(String) };
  }

  async function deleteItem(itemId) {
    const res = await fetch(`${baseUrl}/item/${itemId}${qs()}`, getFetchOptions({ method: 'DELETE' }))
    const data = await res.json()
    if (data.ok) {
      purgeFlowdocTxItem(itemId)
      return true
    }
    throw new Error(data.error || 'Failed to delete item')
  }

  /** 内嵌文档移入侧栏树，与宿主同级（与 FlowDoc docTreeClient 一致） */
  async function promoteSubdocToTree(itemId) {
    const res = await fetch(
      `${baseUrl}/item/${encodeURIComponent(itemId)}/promote-subdoc${qs()}`,
      getFetchOptions({ method: 'POST', body: '{}' }),
    )
    const data = await res.json()
    if (data.ok) {
      // 自身 meta.subdocOf 与原宿主 meta.subdocs 都变了；宿主 id 由调用方另行点名作废
      purgeFlowdocTxItem(itemId)
      return data.item
    }
    throw new Error(data.error || 'Failed to promote subdoc')
  }

  /**
   * 删除内嵌文档：摘除锚点 meta.subdocs 里的指针 + 删除本体，由服务端一次完成。
   *
   * 客户端**不再**自己读锚点、算数组、整份写回——那条老路是 subdoc 丢失的根因：
   * PUT 对 meta 是 merge，但 subdocs 这个 key 一出现就是整数组替换，本地基准只要旧一拍
   * （别端、别标签页，或 agent 在服务端直接建了 subdoc），期间新增的就被连带抹掉指针。
   *
   * @param {string} itemId 内嵌文档 id
   * @param {string} [anchorId] 已知锚点 id，交叉校验用；不匹配服务端回 409 且不做任何改动
   * @returns {Promise<{ anchorId: string, subdocs: unknown[] }>} 服务端回传的最新 subdocs，可直接落 state
   */
  async function deleteSubdoc(itemId, anchorId) {
    const body = anchorId ? JSON.stringify({ anchor_id: String(anchorId) }) : '{}'
    const res = await fetch(
      `${baseUrl}/item/${encodeURIComponent(itemId)}/delete-subdoc${qs()}`,
      getFetchOptions({ method: 'POST', body }),
    )
    const data = await res.json()
    if (data.ok) {
      purgeFlowdocTxItem(itemId)
      if (data.anchor_id) purgeFlowdocTxItem(String(data.anchor_id))
      return {
        anchorId: String(data.anchor_id || anchorId || ''),
        subdocs: Array.isArray(data.subdocs) ? data.subdocs : [],
      }
    }
    throw new Error(data.error || 'Failed to delete subdoc')
  }

  async function updateChildrenOrder(itemId, childrenIds) {
    const res = await fetch(`${baseUrl}/item/${itemId}/children-order${qs()}`, getFetchOptions({
      method: 'PUT',
      body: JSON.stringify({ children: childrenIds }),
    }))
    const data = await res.json()
    if (data.ok) return data.item
    throw new Error(data.error || 'Failed to update children order')
  }

  return {
    getTree,
    getItem,
    getRootFolder,
    getSubtreeFrom,
    getChildren,
    getRootDocs,
    createItem,
    createDoc: (title, parentId) => createItem(title, 'document', parentId),
    createFolder: (name, parentId) => createItem(name, 'folder', parentId),
    createTranscription: (name, parentId) => createItem(name, 'transcription', parentId),
    createWebPage: (name, parentId) => createItem(name, 'webpage', parentId),
    createPaper: (name, parentId) => createItem(name, 'paper', parentId),
    updateItem,
    updateDocTitle: (docId, title) => updateItem(docId, { name: title }),
    deleteItem,
    deleteItems,
    promoteSubdocToTree,
    deleteSubdoc,
    moveItem: (itemId, newParentId) => updateItem(itemId, { parentId: newParentId }),
    updateChildrenOrder,
  }
}

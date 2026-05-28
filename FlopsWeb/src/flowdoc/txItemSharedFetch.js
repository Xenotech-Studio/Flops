/**
 * Cowriter / FlowDoc tx：`GET .../item/{id}` 的全局 in-flight 合并。
 * layout 解析（cowriterSubdocActivation）与 DocTreeManager.getItem 共用，避免同一 doc 连打两次相同 GET。
 */

const inflight = new Map()
/** 串行重复 GET（如 layout 已拉完再 getItem）在 TTL 内复用 JSON，避免第二条网络请求 */
const recentJsonByKey = new Map()
const RECENT_JSON_TTL_MS = 8000
const RECENT_JSON_MAX = 200

function pruneRecentJson(now) {
  if (recentJsonByKey.size <= RECENT_JSON_MAX) return
  const drop = recentJsonByKey.size - RECENT_JSON_MAX
  const entries = [...recentJsonByKey.entries()].sort((a, b) => (a[1].t || 0) - (b[1].t || 0))
  for (let i = 0; i < drop; i += 1) recentJsonByKey.delete(entries[i][0])
}

/**
 * @param {{ baseUrl: string, itemId: string, conversationQuery: string, getAuthHeaders?: () => Record<string, string> }} opts
 * conversationQuery：'' 或 '?conversation_id=...'
 */
/**
 * 清掉某 itemId 的 8s TTL 缓存（所有 base/conversation 维度），让下一次 fetch 真打网络。
 * 用于 doc_update_meta 等服务端改 meta 后的强制刷新。
 */
export function purgeFlowdocTxItem(itemId) {
  const iid = String(itemId ?? '').trim()
  if (!iid) return
  for (const key of [...recentJsonByKey.keys()]) {
    const parts = key.split('\0')
    if (parts[1] === iid) recentJsonByKey.delete(key)
  }
}

/**
 * 同会话内 Cowriter 刚 GET 过 tx/item，聊天工具卡可以直接拿 item.name 当 seed，不必另打 tree/item。
 * 不区分 base/conversation：跨维度只要拿到任意一条已知 name 就好。
 * @returns {string | null}
 */
export function peekFlowdocTxItemName(itemId) {
  const iid = String(itemId ?? '').trim()
  if (!iid) return null
  let bestName = null
  let bestT = 0
  for (const [key, value] of recentJsonByKey) {
    const parts = key.split('\0')
    if (parts[1] !== iid) continue
    const t = Number(value?.t) || 0
    if (t <= bestT) continue
    const nm = value?.data?.item?.name
    if (nm == null) continue
    const s = String(nm).trim()
    if (!s) continue
    bestName = s
    bestT = t
  }
  return bestName
}

export async function fetchFlowdocTxItemGetJson({ baseUrl, itemId, conversationQuery, getAuthHeaders }) {
  const iid = String(itemId ?? '').trim()
  if (!iid) throw new Error('item id required')
  const b = String(baseUrl || '').replace(/\/$/, '')
  let q = String(conversationQuery || '')
  if (q && !q.startsWith('?')) q = `?${q}`
  const key = `${b}\0${iid}\0${q}`
  const now = Date.now()
  const hit = recentJsonByKey.get(key)
  if (hit && now - hit.t < RECENT_JSON_TTL_MS) {
    return hit.data
  }

  const existing = inflight.get(key)
  if (existing) return existing

  const p = (async () => {
    try {
      const headers = typeof getAuthHeaders === 'function' ? { ...getAuthHeaders() } : {}
      const res = await fetch(`${b}/item/${encodeURIComponent(iid)}${q}`, { headers })
      const data = await res.json().catch(() => ({}))
      const t = Date.now()
      recentJsonByKey.set(key, { data, t })
      pruneRecentJson(t)
      return data
    } finally {
      inflight.delete(key)
    }
  })()

  inflight.set(key, p)
  return p
}

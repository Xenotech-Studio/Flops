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

/**
 * Cowriter / FlowDoc tx：`GET .../item/{id}` 的全局 in-flight 合并 + 8s 结果复用。
 * layout 解析（cowriterSubdocActivation）与 DocTreeManager.getItem 共用，避免同一 doc 连打两次相同 GET。
 *
 * ⚠️ 这是**渲染层**缓存，只可用来画界面（type / name / 已知标题兜底）。
 *
 * 两条铁律：
 *   1. 不得把这里读出来的东西当作任何写操作的**基准状态**。服务端才是唯一真源，且
 *      meta.subdocs 这类字段有多个写者（本端、别端/别标签页、agent 工具直接改服务端）。
 *      拿缓存做读改写 = lost update；曾经因此把整片内嵌文档指针写没过（见
 *      FlowDocServer 的 delete-subdoc 端点注释）。需要读改写就把它收进服务端做原子操作。
 *   2. 任何写操作之后必须 purge 对应 itemId，旁路改动（agent 改的是服务端 meta）由
 *      调用方点名 purge。docTreeClient 的 update/delete/promote/deleteSubdoc 已内置。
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

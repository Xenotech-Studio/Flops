/**
 * 父级 item.meta.subdocs：内嵌文档引用（与 FlowDoc src/utils/subdocsMeta.js 一致）
 */

export function normalizeSubdocRefs(meta) {
  const raw = meta && typeof meta === 'object' ? meta.subdocs : null
  if (!Array.isArray(raw)) return []
  const out = []
  for (const x of raw) {
    if (x && typeof x === 'object' && typeof x.id === 'string' && x.id.length > 0) {
      const t = typeof x.type === 'string' ? x.type : ''
      if (t) out.push({ id: x.id, type: t })
    }
  }
  return out
}

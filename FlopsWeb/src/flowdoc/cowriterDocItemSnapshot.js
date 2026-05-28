/**
 * Cowriter session 打开文档前先用上次见过的 type / name / meta 渲染（SWR）：
 * 内存 + localStorage 双层；按 docId 维度键控（不区分 conversation —— 文档元数据不随会话变）。
 * 背景 getItem 回来后调 write 覆盖最新一份；doc_update_meta 之类显式变更则 purge 让下一次回到真请求。
 */

const PERSIST_KEY = "flops-cowriter-doc-item-snapshot-v1";
const PERSIST_MAX_ENTRIES = 200;

const memCache = new Map();

function readFullPersisted() {
  if (typeof localStorage === "undefined") return {};
  try {
    const raw = localStorage.getItem(PERSIST_KEY);
    if (!raw) return {};
    const p = JSON.parse(raw);
    return p && typeof p === "object" && !Array.isArray(p) ? p : {};
  } catch {
    return {};
  }
}

function pickNewer(a, b) {
  if (!a) return b || null;
  if (!b) return a || null;
  return (Number(a.t) || 0) >= (Number(b.t) || 0) ? a : b;
}

/**
 * @returns {{ type: string|null, name: string|null, meta: object, t: number } | null}
 */
export function readCowriterDocItemSnapshot(docId) {
  const id = typeof docId === "string" ? docId.trim() : "";
  if (!id) return null;
  const mem = memCache.get(id) || null;
  const persisted = readFullPersisted()[id] || null;
  return pickNewer(mem, persisted);
}

export function writeCowriterDocItemSnapshot(docId, item) {
  const id = typeof docId === "string" ? docId.trim() : "";
  if (!id || !item || typeof item !== "object") return;
  const snap = {
    type: typeof item.type === "string" ? item.type : null,
    name: item.name != null ? String(item.name) : null,
    meta: item.meta && typeof item.meta === "object" ? item.meta : {},
    t: Date.now(),
  };
  memCache.set(id, snap);
  if (typeof localStorage === "undefined") return;
  try {
    const map = readFullPersisted();
    map[id] = snap;
    const keys = Object.keys(map);
    if (keys.length > PERSIST_MAX_ENTRIES) {
      keys.sort((a, b) => (Number(map[a].t) || 0) - (Number(map[b].t) || 0));
      const drop = keys.length - PERSIST_MAX_ENTRIES;
      for (let i = 0; i < drop; i += 1) delete map[keys[i]];
    }
    localStorage.setItem(PERSIST_KEY, JSON.stringify(map));
  } catch {
    /* quota / private mode */
  }
}

export function purgeCowriterDocItemSnapshot(docId) {
  const id = typeof docId === "string" ? docId.trim() : "";
  if (!id) return;
  memCache.delete(id);
  if (typeof localStorage === "undefined") return;
  try {
    const map = readFullPersisted();
    if (!(id in map)) return;
    delete map[id];
    localStorage.setItem(PERSIST_KEY, JSON.stringify(map));
  } catch {
    /* ignore */
  }
}

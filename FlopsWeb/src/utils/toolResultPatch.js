/**
 * 聊天 SSE：每条 tool_result_chunk 与当前工具 result 合并。
 *
 * 协议分工：服务端统一发 chunk 序列；工具（Python）决定何时 stream_sink。
 * 本文件负责把 chunk 合并进 UI 展示的 result（patches / readings_by_url / stdout_append / set）。
 *
 * path 点分，数字段为数组下标。op: append（字符串追加）| set（整段替换）。
 */

function getAtPath(root, pathStr) {
  if (!pathStr) return root;
  let cur = root;
  for (const p of pathStr.split('.').filter(Boolean)) {
    if (cur == null || typeof cur !== 'object') return undefined;
    cur = /^\d+$/.test(p) ? cur[Number(p)] : cur[p];
  }
  return cur;
}

function setAtPath(root, pathStr, value) {
  const parts = pathStr.split('.').filter(Boolean);
  if (parts.length === 0) return;
  let cur = root;
  for (let i = 0; i < parts.length - 1; i++) {
    const p = parts[i];
    const next = parts[i + 1];
    const nextIsIndex = /^\d+$/.test(next);
    if (/^\d+$/.test(p)) {
      const idx = Number(p);
      while (cur.length <= idx) cur.push(nextIsIndex ? [] : {});
      if (cur[idx] == null || typeof cur[idx] !== 'object') cur[idx] = nextIsIndex ? [] : {};
      cur = cur[idx];
    } else {
      if (cur[p] == null || typeof cur[p] !== 'object') cur[p] = nextIsIndex ? [] : {};
      cur = cur[p];
    }
  }
  const last = parts[parts.length - 1];
  if (/^\d+$/.test(last)) {
    const idx = Number(last);
    while (cur.length <= idx) cur.push(null);
    cur[idx] = value;
  } else {
    cur[last] = value;
  }
}

function appendAtPath(root, pathStr, suffix) {
  if (typeof suffix !== 'string') suffix = String(suffix ?? '');
  const cur = getAtPath(root, pathStr);
  const next =
    (typeof cur === 'string' ? cur : cur == null ? '' : String(cur)) + suffix;
  setAtPath(root, pathStr, next);
}

/**
 * @param {Record<string, unknown>} result — 会被浅拷贝后写入
 * @param {unknown} patches — 单条 patch 或 patch 数组
 * @returns {Record<string, unknown>}
 */
export function applyToolResultPatches(result, patches) {
  const out =
    result != null && typeof result === 'object' && !Array.isArray(result)
      ? { ...result }
      : {};
  const list = Array.isArray(patches) ? patches : patches ? [patches] : [];
  for (const p of list) {
    if (!p || typeof p !== 'object') continue;
    const op = p.op;
    const path = typeof p.path === 'string' ? p.path : '';
    if (!path) continue;
    if (op === 'append') {
      appendAtPath(out, path, p.value);
    } else if (op === 'set') {
      setAtPath(out, path, p.value);
    }
  }
  return out;
}

/**
 * 合并一条 tool_result_chunk 到当前 result（patches + 兼容字段）
 */
export function mergeToolResultChunk(prevResult, chunk) {
  let result =
    prevResult != null && typeof prevResult === 'object' && !Array.isArray(prevResult)
      ? { ...prevResult }
      : {};
  if (chunk.patches != null) {
    result = applyToolResultPatches(result, chunk.patches);
  }
  if (typeof chunk.stdout_append === 'string') {
    result.stdout = (result.stdout || '') + chunk.stdout_append;
  }
  if (chunk.set != null && typeof chunk.set === 'object') {
    result = { ...result, ...chunk.set };
  }
  if (chunk.readings_by_url != null && typeof chunk.readings_by_url === 'object') {
    const prevR = result.readings;
    const base =
      prevR != null && typeof prevR === 'object' && !Array.isArray(prevR) ? { ...prevR } : {};
    result = { ...result, readings: { ...base, ...chunk.readings_by_url } };
  }
  return result;
}

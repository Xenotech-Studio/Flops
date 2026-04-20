/** CoWriter 本地草稿 tab：模型流式调用 create_doc_from_md 时尚无真实 doc_id */

export const FLOPS_COWRITER_CREATE_DRAFT_PREFIX = "__flops_create_draft__:";

export function makeCowriterCreateDraftDocId(panelId, toolIndex) {
  const pid = String(panelId || "").trim();
  const ix = Math.floor(Number(toolIndex));
  const idx = Number.isFinite(ix) ? ix : 0;
  return `${FLOPS_COWRITER_CREATE_DRAFT_PREFIX}${pid}:${idx}`;
}

export function isCowriterCreateDraftDocId(id) {
  return typeof id === "string" && id.startsWith(FLOPS_COWRITER_CREATE_DRAFT_PREFIX);
}

/** 同步到服务端的 cowriter_layout 仅包含真实 FlowDoc id（排除本地草稿 tab）。 */
export function cowriterLayoutDocIdsForServer(openDocIds) {
  const list = Array.isArray(openDocIds) ? openDocIds : [];
  const out = [];
  const seen = new Set();
  for (const x of list) {
    const s = String(x || "").trim();
    if (!s || isCowriterCreateDraftDocId(s) || seen.has(s)) continue;
    seen.add(s);
    out.push(s);
  }
  return out;
}

function scanJsonStringValue(s, startIdx) {
  let i = startIdx;
  let out = "";
  while (i < s.length) {
    const c = s[i];
    if (c === "\\") {
      if (i + 1 < s.length) {
        const n = s[i + 1];
        if (n === "n") {
          out += "\n";
          i += 2;
          continue;
        }
        if (n === "t") {
          out += "\t";
          i += 2;
          continue;
        }
        if (n === "r") {
          out += "\r";
          i += 2;
          continue;
        }
        if (n === '"' || n === "\\" || n === "/") {
          out += n;
          i += 2;
          continue;
        }
        if (n === "u" && i + 5 < s.length) {
          try {
            out += String.fromCharCode(parseInt(s.slice(i + 2, i + 6), 16));
          } catch {
            out += s.slice(i, Math.min(i + 6, s.length));
          }
          i += 6;
          continue;
        }
        out += n;
        i += 2;
        continue;
      }
      break;
    }
    if (c === '"') break;
    out += c;
    i++;
  }
  return out;
}

function extractQuotedField(partialArgs, fieldName) {
  const s = typeof partialArgs === "string" ? partialArgs : "";
  const key = `"${fieldName}"`;
  const ki = s.indexOf(key);
  if (ki < 0) return "";
  const after = s.slice(ki + key.length);
  const m = after.match(/^\s*:\s*"/);
  if (!m) return "";
  const start = ki + key.length + m[0].length;
  return scanJsonStringValue(s, start);
}

/** 从流式累积的 tool arguments JSON 片段解析 create_doc_from_md 字段（未完成字符串也可渐进解码）。 */
export function extractCreateDocFromMdStreamFields(partialArgs) {
  return {
    title: extractQuotedField(partialArgs, "title"),
    initialMd: extractQuotedField(partialArgs, "initial_content_from_md"),
  };
}

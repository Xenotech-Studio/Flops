/** 仅 Web 端：已归档对话 ID 列表，随浏览器持久化 */
const STORAGE_KEY = 'flops_conversation_archived_ids';

function readIds() {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed.map(String) : [];
  } catch {
    return [];
  }
}

function writeIds(ids) {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify([...new Set(ids)]));
  } catch {
    /* ignore quota / private mode */
  }
}

export function getArchivedConversationIds() {
  return new Set(readIds());
}

export function setArchivedConversationIds(idSet) {
  writeIds([...idSet]);
}

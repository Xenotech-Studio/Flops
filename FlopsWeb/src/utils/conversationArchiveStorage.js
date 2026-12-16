/**
 * 历史遗留（仅 Web 端旧版 localStorage）：已归档对话 ID 列表。
 *
 * 账号级跨设备归档已迁移至服务端 `/api/user/conversation-archives`（见 useConversationArchives.js）。
 * 此键无账号隔离、无时间戳/墓碑且服务端无原子 initialize 语义，无法安全判定旧记录是否已在其他端恢复，
 * 因此**不自动迁移、不写入、也不删除**用户浏览器中残留的旧数据，保留只读兼容导出。
 */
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

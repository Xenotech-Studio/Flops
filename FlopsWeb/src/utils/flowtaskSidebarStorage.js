/**
 * 仅 Web 端：FlowTask 项目侧栏的展开/折叠状态持久化。
 * 不持久化项目列表本身（每次进侧栏向后端拉一次）。
 *
 * Keys
 *   flops_sidebar_expanded_flowtask_project_ids
 *     – Set<projectId>，已展开的项目（展开后才显示其子会话）
 *   flops_sidebar_project_archived_expanded_ids
 *     – Set<projectId>，项目内"已归档"折叠区被展开的项目集合
 *   flops_sidebar_global_archived_expanded
 *     – '1' / '0'，全局"已归档"折叠区是否展开
 *   flops_sidebar_expanded_flowtask_folder_ids
 *     – Set<folderId>，已展开的项目内子文件夹
 */

const KEY_EXPANDED_PROJECTS = 'flops_sidebar_expanded_flowtask_project_ids';
const KEY_PROJECT_ARCHIVED_EXPANDED = 'flops_sidebar_project_archived_expanded_ids';
const KEY_GLOBAL_ARCHIVED_EXPANDED = 'flops_sidebar_global_archived_expanded';
const KEY_EXPANDED_FOLDERS = 'flops_sidebar_expanded_flowtask_folder_ids';

function _readSet(key) {
  if (typeof window === 'undefined' || !window.localStorage) return new Set();
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    return new Set(Array.isArray(parsed) ? parsed.map(String) : []);
  } catch {
    return new Set();
  }
}

function _writeSet(key, set) {
  if (typeof window === 'undefined' || !window.localStorage) return;
  try {
    window.localStorage.setItem(key, JSON.stringify([...new Set(set)]));
  } catch {
    /* ignore quota / private mode */
  }
}

export function getExpandedFlowtaskProjectIds() {
  return _readSet(KEY_EXPANDED_PROJECTS);
}

export function setExpandedFlowtaskProjectIds(idSet) {
  _writeSet(KEY_EXPANDED_PROJECTS, idSet);
}

export function getProjectArchivedExpandedIds() {
  return _readSet(KEY_PROJECT_ARCHIVED_EXPANDED);
}

export function setProjectArchivedExpandedIds(idSet) {
  _writeSet(KEY_PROJECT_ARCHIVED_EXPANDED, idSet);
}

export function getGlobalArchivedSectionExpanded() {
  if (typeof window === 'undefined' || !window.localStorage) return false;
  try {
    return window.localStorage.getItem(KEY_GLOBAL_ARCHIVED_EXPANDED) === '1';
  } catch {
    return false;
  }
}

export function setGlobalArchivedSectionExpanded(value) {
  if (typeof window === 'undefined' || !window.localStorage) return;
  try {
    window.localStorage.setItem(KEY_GLOBAL_ARCHIVED_EXPANDED, value ? '1' : '0');
  } catch {
    /* ignore */
  }
}

export function getExpandedFlowtaskFolderIds() {
  return _readSet(KEY_EXPANDED_FOLDERS);
}

export function setExpandedFlowtaskFolderIds(idSet) {
  _writeSet(KEY_EXPANDED_FOLDERS, idSet);
}

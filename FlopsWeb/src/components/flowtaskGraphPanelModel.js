export const EMPTY_MENU_EXTRAS = Object.freeze([]);

/**
 * Build a string-keyed lookup map preserving exact Array.prototype.find
 * first-match semantics for handleNodeSelect.
 */
export function buildTaskByIdMap(tasks) {
  const map = new Map();
  if (!Array.isArray(tasks)) return map;
  for (let i = 0; i < tasks.length; i += 1) {
    const task = tasks[i];
    if (!task) continue;
    const key = String(task.id);
    if (!map.has(key)) map.set(key, task);
  }
  return map;
}

export function findTaskById(taskByIdMap, nodeId) {
  if (!nodeId || !(taskByIdMap instanceof Map)) return undefined;
  return taskByIdMap.get(String(nodeId));
}

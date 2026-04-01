/** 设置 → Agents → 中长期记忆编辑区；与 `location.hash` 一致（含 `#` 时去掉 `#` 再比较） */
export const SETTINGS_AGENT_MEMORY_HASH = 'settings-agent-memory';

/** 顶层分区路径：`/settings/prefs` | `/settings/models` | `/settings/agents` | `/settings/usage` */
export function settingsSectionHref(sectionId) {
  return `/settings/${sectionId}`;
}

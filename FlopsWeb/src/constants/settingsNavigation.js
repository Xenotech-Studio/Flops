/** 设置 →「身份与记忆」(/settings/agents)：中长期记忆编辑区；与 `location.hash` 一致（含 `#` 时去掉 `#` 再比较） */
export const SETTINGS_AGENT_MEMORY_HASH = 'settings-agent-memory';

/** 与 `SETTINGS_SECTIONS[].id` 一致，供路由解析等复用（非法段回退 `prefs`） */
export const SETTINGS_ROUTE_SECTION_IDS = ['prefs', 'notifications', 'models', 'usage', 'agents', 'devices', 'skills', 'about'];
const SETTINGS_ROUTE_SECTION_SET = new Set(SETTINGS_ROUTE_SECTION_IDS);

/** 顶层分区路径：`/settings/prefs` | `/settings/models` | `/settings/usage` | `/settings/devices` | … */
export function settingsSectionHref(sectionId) {
  return `/settings/${sectionId}`;
}

/**
 * 由当前 pathname 解析设置顶层分区（弹窗宽度等）。
 * `/settings`、`/settings/` → `prefs`；非法段与非设置路径 → `prefs`
 */
export function parseSettingsRouteSection(pathname) {
  if (typeof pathname !== 'string') return 'prefs';
  const m = /^\/settings(?:\/([^/]+))?$/i.exec(pathname.trim());
  if (!m) return 'prefs';
  const seg = (m[1] || '').trim();
  if (!seg) return 'prefs';
  return SETTINGS_ROUTE_SECTION_SET.has(seg) ? seg : 'prefs';
}

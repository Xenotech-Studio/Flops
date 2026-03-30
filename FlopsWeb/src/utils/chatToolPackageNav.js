export const TOOL_PACKAGE_NAV_NAMES = ['open_tool_packages', 'close_tool_packages'];

export function isToolPackageNav(name) {
  return TOOL_PACKAGE_NAV_NAMES.includes(name);
}

export function getToolPackageNavLabel(name, args) {
  let paths = [];
  try {
    const raw = typeof args === 'string' ? args : args && typeof args === 'object' ? JSON.stringify(args) : '{}';
    const obj = typeof raw === 'string' ? JSON.parse(raw || '{}') : raw;
    paths = Array.isArray(obj.package_paths) ? obj.package_paths : [];
  } catch {
    /* ignore */
  }
  const list = paths.map((p) => (typeof p === 'string' ? p : String(p))).filter(Boolean);
  const isOpen = name === 'open_tool_packages';
  if (list.length === 0) return isOpen ? '工具包已激活' : '工具包已关闭';
  if (list.length === 1) return `${list[0]} 工具包已${isOpen ? '激活' : '关闭'}`;
  return `${list[0]} 等 ${list.length} 个工具包已${isOpen ? '激活' : '关闭'}`;
}

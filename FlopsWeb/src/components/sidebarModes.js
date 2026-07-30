import { FileText, Workflow } from 'lucide-react';

/**
 * 左侧工作区二态：文档(Cowriter) | 项目(Coplanner)。
 * 单一来源，供 SidebarModeSwitcher（宽版分段胶囊）复用，保证图标 / 文案 / 顺序一致。
 * （Web 暂无 Cocoder 代码工作区，故只列这两态；Desktop 版另含 code。）
 */
export const SIDEBAR_MODES = [
  { key: 'cowriter', label: '文档', Icon: FileText },
  { key: 'coplanner', label: '项目', Icon: Workflow },
];

export const SIDEBAR_MODE_MAP = SIDEBAR_MODES.reduce((acc, m) => {
  acc[m.key] = m;
  return acc;
}, {});

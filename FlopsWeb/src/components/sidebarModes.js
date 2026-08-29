import { FileText, Workflow, Code2 } from 'lucide-react';

/**
 * 左侧工作区三态：文档(Cowriter) | 项目(Coplanner) | 代码(Cocoder)。
 * 单一来源，供 SidebarModeSwitcher（宽版分段胶囊）复用，保证图标 / 文案 / 顺序一致。
 * （Web W2 接入 Cocoder 代码工作区，label/Icon 与 Desktop 对齐。）
 */
export const SIDEBAR_MODES = [
  { key: 'cowriter', label: '文档', Icon: FileText },
  { key: 'coplanner', label: '项目', Icon: Workflow },
  { key: 'cocoder', label: '代码', Icon: Code2 },
];

export const SIDEBAR_MODE_MAP = SIDEBAR_MODES.reduce((acc, m) => {
  acc[m.key] = m;
  return acc;
}, {});

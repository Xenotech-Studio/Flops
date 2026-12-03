import { useEffect, useRef, useState } from 'react';
import { SIDEBAR_MODES } from './sidebarModes.js';

/** 单个 tab 文字模式渲染所需最小宽度（px，含 padding + gap）。 */
const TAB_MIN_TEXT_WIDTH = 72;
/** 承载查询上下文的父级槽——ResizeObserver 监控它的可用宽度。 */
const HEADER_SLOT_SELECTOR = '.cowriter-flowdoc-tree-panel-header-slot';

/**
 * 左侧工作区模式切换器：文档(Cowriter) | 项目(Coplanner) | 代码(Cocoder)。
 * 灰色轨道 + 选中项白色浮片（与 FlowTask ProjectViewToggle 一致）。
 * 各 mode 的「打开项」互相独立：切换只翻当前可见 mode，不动其它 mode 的状态。
 *
 * activeModes: string[]，只渲染「当前有打开项」的 mode（如 ["cowriter","coplanner"]）。
 * 传数组时按其过滤 pills；不传（undefined）时退化为显示全部态，保持向后兼容。
 *
 * labels：
 *   "auto"（默认）宽版目录列 header 的用法：有地方就带文字，父级槽太窄时非激活项收成图标、
 *          激活项仍带文字（--icons，ResizeObserver 判定）；仅 1 个可用模式时不渲染。
 *   "none" 全部只有图标、激活项也不带文字（--icons-all）：给窄屏侧栏隐藏时的顶栏标签轨道使用，
 *          空数组返回 null。
 */
export default function SidebarModeSwitcher({ mode, onSelectMode, activeModes, labels = 'auto' }) {
  const modes = Array.isArray(activeModes)
    ? SIDEBAR_MODES.filter((m) => activeModes.includes(m.key))
    : SIDEBAR_MODES;
  const tabCount = modes.length;
  const iconsAll = labels === 'none';

  const rootRef = useRef(null);
  const [iconsOnly, setIconsOnly] = useState(false);

  // 窄屏图标化：按 tab 数量动态算所需宽度，监控父级槽的可用宽度与之比较。
  // 1 个 tab 永不折叠（宽度再窄也保留文字）。全 icon 档位没有文字可折，不监控。
  useEffect(() => {
    if (tabCount <= 1 || iconsAll) {
      setIconsOnly(false);
      return undefined;
    }
    const slot = rootRef.current?.closest(HEADER_SLOT_SELECTOR);
    if (!slot || typeof ResizeObserver === 'undefined') return undefined;

    const required = tabCount * TAB_MIN_TEXT_WIDTH;
    const update = () => setIconsOnly(slot.clientWidth < required);
    update();
    const ro = new ResizeObserver(update);
    ro.observe(slot);
    return () => ro.disconnect();
  }, [tabCount, iconsAll]);

  // wide-tree header 只有一个可切换目标时不渲染（保持宽屏既有行为）；全 icon 顶栏胶囊仅空数组不渲染。
  if (iconsAll ? modes.length === 0 : modes.length <= 1) return null;
  return (
    <div
      ref={rootRef}
      className={`sidebar-mode-switcher${iconsOnly ? ' sidebar-mode-switcher--icons' : ''}${
        iconsAll ? ' sidebar-mode-switcher--icons-all' : ''
      }`}
      role="tablist"
      aria-label="左侧工作区模式"
    >
      {modes.map(({ key, label, Icon }) => {
        const active = mode === key;
        return (
          <button
            key={key}
            type="button"
            role="tab"
            data-workspace-mode={key}
            aria-selected={active}
            className={`sidebar-mode-switcher__seg${active ? ' sidebar-mode-switcher__seg--active' : ''}`}
            title={label}
            aria-label={iconsAll ? label : undefined}
            onClick={() => {
              if (!active && typeof onSelectMode === 'function') onSelectMode(key);
            }}
          >
            <Icon className="sidebar-mode-switcher__icon" size={13} strokeWidth={2} aria-hidden />
            {iconsAll ? null : <span className="sidebar-mode-switcher__label">{label}</span>}
          </button>
        );
      })}
    </div>
  );
}

import { useEffect, useRef, useState } from 'react';
import { SIDEBAR_MODES } from './sidebarModes.js';

/** 单个 tab 文字模式渲染所需最小宽度（px，含 padding + gap）。 */
const TAB_MIN_TEXT_WIDTH = 72;
/** 承载查询上下文的父级槽——ResizeObserver 监控它的可用宽度。 */
const HEADER_SLOT_SELECTOR = '.cowriter-flowdoc-tree-panel-header-slot';

/**
 * 左侧工作区模式切换器：文档(Cowriter) | 项目(Coplanner)。
 * 灰色轨道 + 选中项白色浮片（与 FlowTask ProjectViewToggle 一致）。
 * 两个 mode 的「打开项」互相独立：切换只翻当前可见 mode，不动其它 mode 的状态。
 *
 * activeModes: string[]，只渲染「当前有打开项」的 mode（如 ["cowriter","coplanner"]）。
 * 传数组时按其过滤 pills；空/单元素数组返回 null（无可切换目标时整块不渲染）。
 * 不传（undefined）时退化为显示全部态，保持向后兼容。
 */
export default function SidebarModeSwitcher({ mode, onSelectMode, activeModes }) {
  const modes = Array.isArray(activeModes)
    ? SIDEBAR_MODES.filter((m) => activeModes.includes(m.key))
    : SIDEBAR_MODES;
  const tabCount = modes.length;

  const rootRef = useRef(null);
  const [iconsOnly, setIconsOnly] = useState(false);

  // 窄屏图标化：按 tab 数量动态算所需宽度，监控父级槽的可用宽度与之比较。
  // 1 个 tab 永不折叠（宽度再窄也保留文字）。
  useEffect(() => {
    if (tabCount <= 1) {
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
  }, [tabCount]);

  // 只有一个可切换目标时不渲染（没得切）。
  if (modes.length <= 1) return null;
  return (
    <div
      ref={rootRef}
      className={`sidebar-mode-switcher${iconsOnly ? ' sidebar-mode-switcher--icons' : ''}`}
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
            aria-selected={active}
            className={`sidebar-mode-switcher__seg${active ? ' sidebar-mode-switcher__seg--active' : ''}`}
            title={label}
            onClick={() => {
              if (!active && typeof onSelectMode === 'function') onSelectMode(key);
            }}
          >
            <Icon className="sidebar-mode-switcher__icon" size={13} strokeWidth={2} aria-hidden />
            <span className="sidebar-mode-switcher__label">{label}</span>
          </button>
        );
      })}
    </div>
  );
}

import React from 'react';
import { RefreshCw } from 'lucide-react';

/**
 * 模式切换图标（Web，照 Desktop 同款）：在主体 Lucide 图标（FileText/Workflow/Code2）右下角用
 * CSS mask 挖一个圆形缺口，缺口里嵌一个小号循环箭头，暗示「点击可切换模式」。主体 + 角标两个
 * 元素叠放，缺口靠 radial-gradient mask 实现。badge=false 时退化为纯主体图标（目录位复用时不加）。
 */
export default function ModeSwitchIcon({ Icon, size = 14, strokeWidth = 2, badge = true, className = '' }) {
  if (!Icon) return null;
  if (!badge) {
    return <Icon size={size} strokeWidth={strokeWidth} aria-hidden className={className} />;
  }
  const badgeSize = size * 0.65;
  const notchPx = size * 0.6; // 缺口半径：够大让循环箭头完全避让主体图标
  const shiftPx = size * 0.1; // 角标向右下角外推量
  return (
    <span
      className={`mode-switch-icon${className ? ` ${className}` : ''}`}
      style={{
        width: size,
        height: size,
        '--msi-notch': `${notchPx}px`,
        '--msi-shift': `${shiftPx}px`,
      }}
      aria-hidden
    >
      <Icon size={size} strokeWidth={strokeWidth} className="mode-switch-icon__main" aria-hidden />
      <RefreshCw size={badgeSize} strokeWidth={2.75} className="mode-switch-icon__badge" aria-hidden />
    </span>
  );
}

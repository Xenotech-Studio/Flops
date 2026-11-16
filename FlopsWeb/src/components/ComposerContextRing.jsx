import React from "react";

/**
 * 输入框下方工具行旁：显示尺寸为 1em，由外层 .chat-composer-context-ring-pack 的 font-size
 * 控制，与同行汉字视觉同量级（约 16px）。
 */
const VB = 16;

export default function ComposerContextRing({ percent }) {
  const known = typeof percent === "number" && Number.isFinite(percent);
  const p = known ? Math.min(100, Math.max(0, percent)) : 0;
  const stroke = 2;
  const r = (VB - stroke) / 2;
  const cx = VB / 2;
  const cy = VB / 2;
  const c = 2 * Math.PI * r;
  const dash = (p / 100) * c;

  return (
    <svg
      className="composer-context-ring-svg"
      width="1em"
      height="1em"
      viewBox={`0 0 ${VB} ${VB}`}
      aria-hidden
    >
      <circle className="composer-context-ring-track" cx={cx} cy={cy} r={r} fill="none" strokeWidth={stroke} />
      {known ? <circle
        className="composer-context-ring-progress"
        cx={cx}
        cy={cy}
        r={r}
        fill="none"
        strokeWidth={stroke}
        strokeLinecap={p > 0.5 ? 'round' : 'butt'}
        strokeDasharray={`${dash} ${c}`}
        transform={`rotate(-90 ${cx} ${cy})`}
      /> : null}
    </svg>
  );
}

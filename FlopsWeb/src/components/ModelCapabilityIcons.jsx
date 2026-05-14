import { useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Type, Image, ScanText, Brain } from 'lucide-react';
import './ModelCapabilityIcons.css';

/** BrainCog 的脑形轮廓抽出来 + 把中间齿轮去掉 = "空心大脑"，本身作为"不思考"图标。
 *  paths 取自 lucide-react v0.562 brain-cog.js 的 6 条 brain outline，删了 8 条齿 + 中心 circle。 */
const BRAIN_HOLLOW_OUTLINE_PATHS = [
  'M17.598 6.5A3 3 0 1 0 12 5a3 3 0 0 0-5.63-1.446 3 3 0 0 0-.368 1.571 4 4 0 0 0-2.525 5.771',
  'M17.998 5.125a4 4 0 0 1 2.525 5.771',
  'M19.505 10.294a4 4 0 0 1-1.5 7.706',
  'M4.032 17.483A4 4 0 0 0 11.464 20c.18-.311.892-.311 1.072 0a4 4 0 0 0 7.432-2.516',
  'M4.5 10.291A4 4 0 0 0 6 18',
  'M6.002 5.125a3 3 0 0 0 .4 1.375',
];

export function BrainHollow({ size = 16, strokeWidth = 2, className, ...rest }) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      {...rest}
    >
      {BRAIN_HOLLOW_OUTLINE_PATHS.map((d, i) => (
        <path key={i} d={d} />
      ))}
    </svg>
  );
}

/** 空心大脑里塞一个闪电 = "自适应思考"：脑子在但只在需要时点火。
 *  闪电直接用 lucide Zap 的官方 path，按 0.55 缩放居中到脑内 (12, 12)，filled，不描边——
 *  小尺寸下 outlined 闪电细节糊在一起认不出，solid 形状识别度高很多。 */
const ZAP_PATH =
  'M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z';

export function BrainSpark({ size = 16, strokeWidth = 2, className, ...rest }) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      {...rest}
    >
      {BRAIN_HOLLOW_OUTLINE_PATHS.map((d, i) => (
        <path key={i} d={d} />
      ))}
      <g className="brain-spark-bolt" transform="translate(5.4 5.4) scale(0.55)">
        <path d={ZAP_PATH} fill="currentColor" stroke="none" />
      </g>
    </svg>
  );
}

/** 能力图标：四态（on / inferred / struck / off）。Admin 与普通用户复用同一份视觉与逻辑。
 *  hover tooltip 用 React portal 渲染到 document.body，避免被祖先 overflow 容器
 *  （上拉框 overflow-x:auto / allowlist 行 max-height + overflow-y:auto）当作溢出内容触发滚动条。 */
export function ModelCapabilityIcon({
  supported,
  tested,
  nativelySupported,
  Icon,
  label,
  size = 14,
  extraTooltip,
  onContextMenu,
}) {
  let state;
  if (supported) state = nativelySupported === false ? 'inferred' : 'on';
  else if (tested) state = 'struck';
  else state = 'off';
  const stateLabel =
    state === 'on'
      ? '已具备'
      : state === 'inferred'
        ? '实测合格（非原生支持）'
        : state === 'struck'
          ? '已测、不具备'
          : '未测';
  const tipParts = [`${label} · ${stateLabel}`];
  if (extraTooltip) tipParts.push(extraTooltip);
  if (onContextMenu) tipParts.push('（右键可单独测试此项）');
  const tipText = tipParts.join('\n');

  const wrapRef = useRef(null);
  const [tipPos, setTipPos] = useState(null);

  const showTip = () => {
    if (!wrapRef.current) return;
    const r = wrapRef.current.getBoundingClientRect();
    // 视口坐标：tooltip 锚点 = icon 顶端中点上方 6px；最终 translate(-50%, -100%) 把 tip
    // 自己的右下角拉到锚点上方。
    setTipPos({ x: r.left + r.width / 2, y: r.top - 6 });
  };
  const hideTip = () => setTipPos(null);

  return (
    <>
      <span
        ref={wrapRef}
        className={`cap-icon-wrap cap-icon-wrap--${state}`}
        aria-label={`${label}：${stateLabel}`}
        onContextMenu={onContextMenu}
        onMouseEnter={showTip}
        onMouseLeave={hideTip}
        onFocus={showTip}
        onBlur={hideTip}
        style={{ '--cap-icon-size': `${size}px` }}
      >
        <Icon
          className="cap-icon"
          size={size}
          strokeWidth={state === 'on' ? 2.25 : state === 'inferred' ? 2.0 : 1.65}
          aria-hidden
        />
      </span>
      {tipPos && typeof document !== 'undefined'
        ? createPortal(
            <div
              className="cap-icon-tooltip"
              style={{ left: `${tipPos.x}px`, top: `${tipPos.y}px` }}
              role="tooltip"
            >
              {tipText}
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

/** 把后端两种形态归一成嵌套 {basic_text:{supports,last_run_id,updated_at}, ...}：
 *  - capabilitiesMap 已经是嵌套（从 /models/config 的 model_capabilities[mid]）
 *  - adminRow 是 admin catalog 的扁平形态 (supports_basic_text / basic_text_last_run_id …) */
const BRANCH_KEYS = [
  'basic_text',
  'image_understanding',
  'text_reading',
  'thinking',
  'thinking_adaptive',
  'thinking_disabled',
];

function readCap(caps, adminRow, branchKey) {
  if (caps && typeof caps === 'object' && caps[branchKey] && typeof caps[branchKey] === 'object') {
    const sub = caps[branchKey];
    return {
      supports: !!sub.supports,
      last_run_id: sub.last_run_id ?? null,
      updated_at: sub.updated_at ?? null,
    };
  }
  if (adminRow && typeof adminRow === 'object') {
    return {
      supports: !!adminRow[`supports_${branchKey}`],
      last_run_id: adminRow[`${branchKey}_last_run_id`] ?? null,
      updated_at: adminRow[`${branchKey}_updated_at`] ?? null,
    };
  }
  return { supports: false, last_run_id: null, updated_at: null };
}

/** 6 个能力图标一整行：basic_text / image_understanding / text_reading / thinking / thinking_adaptive / thinking_disabled。
 *
 *  Props:
 *  - capabilities  嵌套形态 { basic_text:{supports,last_run_id,...}, ...}（/models/config 的 model_capabilities[mid]）
 *  - adminRow      扁平形态（admin catalog row），二选一
 *  - supportedThinkingStrengths  该模型在 thinking 维度可下发的强度档 array，用于 thinking icon 的 tooltip 与 adaptive icon 的 nativelySupported 判定
 *  - size          icon 大小（px）。默认 14；聊天底部小尺寸传 12 也行
 *  - className     wrap span 额外类名
 *  - compact       true 时只显示"已具备"的核心能力（basic_text / image_understanding / text_reading / thinking），
 *                  自动隐藏自适应思考 / 不思考 / 未测 / 已测不具备的项。聊天底部下拉用此模式。
 *  - onContextMenuForKey  (branchKey) => onContextMenu handler。Admin 用，让某些图标支持右键单独测试 */
export default function ModelCapabilityIcons({
  capabilities,
  adminRow,
  supportedThinkingStrengths,
  size = 14,
  className,
  compact = false,
  onContextMenuForKey,
}) {
  const strengthsArr = Array.isArray(supportedThinkingStrengths) ? supportedThinkingStrengths : [];
  const strengthsTooltip = strengthsArr.length
    ? `可下发强度档：${strengthsArr.join(' / ')}`
    : '此模型在 thinking 维度不接受任何参数';
  const adaptiveNative = strengthsArr.length ? strengthsArr.includes('adaptive') : undefined;
  // adaptive icon 的 extraTooltip：把"参数是否原生"和"实测结果"组合成一句人话
  const adaptiveCap = readCap(capabilities, adminRow, 'thinking_adaptive');
  const adaptiveTested = !!adaptiveCap.last_run_id;
  const adaptiveSupported = !!adaptiveCap.supports;
  let adaptiveTip;
  if (adaptiveNative === undefined) {
    adaptiveTip = strengthsTooltip;
  } else if (adaptiveNative && adaptiveSupported) {
    adaptiveTip = '此模型可下发 adaptive 参数，实测也合格';
  } else if (adaptiveNative && adaptiveTested && !adaptiveSupported) {
    adaptiveTip = '此模型可下发 adaptive 参数，但实测未通过';
  } else if (adaptiveNative) {
    adaptiveTip = '此模型可下发 adaptive 参数（让模型自决），未实测';
  } else if (adaptiveSupported) {
    adaptiveTip = '此模型不接受 adaptive 参数，但实测行为上确实自适应';
  } else if (adaptiveTested) {
    adaptiveTip = '此模型不接受 adaptive 参数，实测也未表现自适应';
  } else {
    adaptiveTip = '此模型不接受 adaptive 参数，能否真自适应须实测';
  }

  const allItems = [
    { key: 'basic_text', Icon: Type, label: '基本文字输出' },
    { key: 'image_understanding', Icon: Image, label: '读图' },
    { key: 'text_reading', Icon: ScanText, label: '图中文字认读' },
    { key: 'thinking', Icon: Brain, label: '思考', extraTooltip: strengthsTooltip },
    {
      key: 'thinking_adaptive',
      Icon: BrainSpark,
      label: '自适应思考',
      extraTooltip: adaptiveTip,
      nativelySupported: adaptiveNative,
    },
    { key: 'thinking_disabled', Icon: BrainHollow, label: '不思考' },
  ];

  // compact 模式：剔除"自适应思考 / 不思考"两项 + 只保留已具备的核心能力（剔除 supports=false）。
  // 用于聊天底部下拉这种"信息密度要低"的场景——只让用户一眼看到这个模型实际能干嘛。
  const items = compact
    ? allItems.filter((it) => {
        if (it.key === 'thinking_adaptive' || it.key === 'thinking_disabled') return false;
        return !!readCap(capabilities, adminRow, it.key).supports;
      })
    : allItems;

  if (items.length === 0) return null;

  return (
    <span className={`cap-icon-row${className ? ' ' + className : ''}`}>
      {items.map((it) => {
        const cap = readCap(capabilities, adminRow, it.key);
        return (
          <ModelCapabilityIcon
            key={it.key}
            supported={!!cap.supports}
            tested={!!cap.last_run_id}
            nativelySupported={it.nativelySupported}
            Icon={it.Icon}
            label={it.label}
            size={size}
            extraTooltip={it.extraTooltip}
            onContextMenu={onContextMenuForKey ? onContextMenuForKey(it.key) : undefined}
          />
        );
      })}
    </span>
  );
}

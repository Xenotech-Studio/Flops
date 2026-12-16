import { useEffect, useLayoutEffect, useRef, useState } from 'react';

/**
 * 思考强度与速度偏好选择器：复用 ModelPicker 的视觉模式（trigger + popup menu）。
 *
 * - 思考强度：仅在模型支持 ≥1 个有粒度的强度档（adaptive / low / medium / high / xhigh / max / ultra）时展示。
 * - 速度偏好：仅在当前账号+模型目录声明了加速档（fast / ultrafast），或需要展示“已存选择当前不可用”状态时，
 *   在同一上拉框底部加分隔并展示紧凑的「速度偏好」切换区；不支持加速档时保持旧面板不变。
 * - 支持速度但无思考选项时，仍可从同一入口打开上拉框切换速度。
 *
 * Props:
 *  - options: string[]          当前模型的 supported_thinking_strengths（来自后端 /models/config）
 *  - value:   string|null       当前选中的思考强度（null 视作回到"默认"）
 *  - onChange(strength)         用户选了某个思考强度
 *  - speedOptions?: ('fast'|'ultrafast')[]|null  当前完整模型目录声明的可用加速档
 *  - speedValue?: 'standard'|'fast'|'ultrafast'  当前生效的速度偏好（默认 'standard'）
 *  - onSpeedChange?(mode)       用户切换速度偏好
 *  - unavailableSpeed?: 'fast'|'ultrafast'|null  原保存的加速档现已不可用时的提示态
 *  - lang?: 'zh'|'en'           界面语言
 */

const STRENGTH_LABELS = {
  adaptive: '自动',
  minimal: '极低',
  low: '低',
  medium: '中',
  high: '高',
  xhigh: '极高',
  max: '最高',
  ultra: 'Ultra',
  disabled: '关',
  enabled: '开',
};

const STRENGTH_DESCRIPTIONS = {
  adaptive: '模型自决思考量',
  minimal: '极少量思考',
  low: '少量思考',
  medium: '中等思考',
  high: '深度思考',
  xhigh: '更深入思考',
  max: '最高强度思考',
  ultra: '模型目录声明的 Ultra 思考档位',
  disabled: '不思考',
  enabled: '开启思考',
};

const KNOWN_SPEED_MODES = ['fast', 'ultrafast'];

function speedModeLabel(mode, en) {
  if (mode === 'fast') return 'Fast';
  if (mode === 'ultrafast') return 'Ultrafast';
  return en ? 'Standard' : '标准';
}

/** 仅保留有意义、可选择的强度档；过滤掉 "always-on (不可关)" 这种纯展示标签。 */
const KNOWN_STRENGTHS = ['adaptive', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'disabled'];
/** 显示阈值：至少要有一个"有粒度的"强度档（adaptive 或 minimal/low/medium/high/xhigh/max/ultra）。
 *  Qwen3 / DeepSeek 这种只有 enabled/disabled 的开关型不显示——server 自动决策已经足够。 */
const GRANULAR_STRENGTHS = ['adaptive', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'];

function filterStrengthOptions(options) {
  if (!Array.isArray(options)) return [];
  return KNOWN_STRENGTHS.filter((s) => options.includes(s));
}

function filterSpeedOptions(speedOptions) {
  if (!Array.isArray(speedOptions)) return [];
  return KNOWN_SPEED_MODES.filter((mode) => speedOptions.includes(mode));
}

export default function ThinkingStrengthPicker({
  options,
  value,
  onChange,
  speedOptions = null,
  speedValue = 'standard',
  onSpeedChange = null,
  unavailableSpeed = null,
  lang = 'zh',
  extraClassName = '',
}) {
  const [isOpen, setIsOpen] = useState(false);
  const menuRef = useRef(null);
  const popupRef = useRef(null);
  const en = lang === 'en';
  const filteredOptions = filterStrengthOptions(options);
  const hasGranular =
    Array.isArray(options) && options.some((s) => GRANULAR_STRENGTHS.includes(s));
  const hasThinking = hasGranular && filteredOptions.length > 0;
  const filteredSpeedOptions = filterSpeedOptions(speedOptions);
  const canChangeSpeed = typeof onSpeedChange === 'function';
  const hasSpeed = canChangeSpeed && filteredSpeedOptions.length > 0;
  const normalizedUnavailableSpeed =
    canChangeSpeed && KNOWN_SPEED_MODES.includes(unavailableSpeed) ? unavailableSpeed : null;
  const showSpeedSection = hasSpeed || Boolean(normalizedUnavailableSpeed);
  const effectiveSpeed =
    speedValue && filteredSpeedOptions.includes(speedValue) ? speedValue : 'standard';

  useEffect(() => {
    if (!isOpen) return undefined;
    const onDocMouseDown = (e) => {
      if (menuRef.current && menuRef.current.contains(e.target)) return;
      setIsOpen(false);
    };
    const onKey = (e) => {
      if (e.key === 'Escape') setIsOpen(false);
    };
    document.addEventListener('mousedown', onDocMouseDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDocMouseDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [isOpen]);

  useLayoutEffect(() => {
    if (!isOpen || !popupRef.current) return undefined;
    const clamp = () => {
      const el = popupRef.current;
      if (!el) return;
      el.style.transform = '';
      const rect = el.getBoundingClientRect();
      const margin = 12;
      let shift = 0;
      if (rect.right > window.innerWidth - margin) {
        shift -= rect.right - (window.innerWidth - margin);
      }
      if (rect.left + shift < margin) {
        shift += margin - (rect.left + shift);
      }
      const rounded = Math.round(shift);
      el.style.transform = rounded ? `translateX(${rounded}px)` : '';
    };
    clamp();
    window.addEventListener('resize', clamp);
    return () => window.removeEventListener('resize', clamp);
  }, [isOpen, hasThinking, filteredSpeedOptions.length, normalizedUnavailableSpeed]);

  if (!hasThinking && !showSpeedSection) return null;

  const currentLabel = STRENGTH_LABELS[value] || '自动';
  const speedLabel = speedModeLabel(effectiveSpeed, en);
  const triggerText = hasThinking
    ? effectiveSpeed !== 'standard'
      ? `思考·${currentLabel} · ${speedLabel}`
      : `思考·${currentLabel}`
    : en
      ? `Speed · ${speedLabel}`
      : `速度·${speedLabel}`;
  const triggerTitle = hasThinking
    ? showSpeedSection
      ? en
        ? `Thinking: ${currentLabel} · Speed: ${speedLabel}`
        : `思考强度：${currentLabel} · 速度偏好：${speedLabel}`
      : `思考强度：${currentLabel}`
    : en
      ? `Speed preference: ${speedLabel}`
      : `速度偏好：${speedLabel}`;
  const rowClassName = `model-row${extraClassName ? ` ${extraClassName}` : ''}`;
  const speedChoices = ['standard', ...filteredSpeedOptions];

  return (
    <div className={rowClassName}>
      <div className="model-select-wrap" ref={menuRef}>
        <button
          type="button"
          className="model-trigger"
          onClick={() => setIsOpen((s) => !s)}
          aria-haspopup={showSpeedSection ? 'dialog' : 'listbox'}
          aria-expanded={isOpen}
          title={triggerTitle}
        >
          <span className="model-value">{triggerText}</span>
          {normalizedUnavailableSpeed ? (
            <span
              className="thinking-speed-alert-dot"
              aria-hidden="true"
              title={
                en
                  ? `${speedModeLabel(normalizedUnavailableSpeed, true)} unavailable; using Standard`
                  : `原选 ${speedModeLabel(normalizedUnavailableSpeed, false)} 当前不可用，已回退标准`
              }
            />
          ) : null}
          <svg
            viewBox="0 0 12 12"
            className={`model-chevron${isOpen ? ' is-open' : ''}`}
            aria-hidden="true"
          >
            <path d="M2.25 4.25L6 8L9.75 4.25" />
          </svg>
        </button>
        {isOpen ? (
          showSpeedSection ? (
            <div
              ref={popupRef}
              className="model-menu thinking-speed-menu"
              role="dialog"
              aria-label={
                hasThinking
                  ? en ? 'Thinking and speed preferences' : '思考强度与速度偏好'
                  : en ? 'Speed preference' : '速度偏好'
              }
            >
              {hasThinking ? (
                <div className="thinking-speed-options" role="listbox" aria-label="选择思考强度">
                  {filteredOptions.map((s) => (
                    <button
                      type="button"
                      key={s}
                      role="option"
                      aria-selected={s === value}
                      className={`model-option${s === value ? ' is-selected' : ''}`}
                      onClick={() => {
                        onChange(s);
                        setIsOpen(false);
                      }}
                    >
                      <span className="model-option-label">{STRENGTH_LABELS[s] || s}</span>
                      <span className="model-option-sub">{STRENGTH_DESCRIPTIONS[s] || ''}</span>
                    </button>
                  ))}
                </div>
              ) : null}
              {hasThinking ? <div className="thinking-speed-divider" role="separator" /> : null}
              <div className="thinking-speed-section">
                <div className="thinking-speed-header">
                  <span className="thinking-speed-title">{en ? 'Speed preference' : '速度偏好'}</span>
                </div>
                <div
                  className="thinking-speed-segmented"
                  role="radiogroup"
                  aria-label={en ? 'Speed preference' : '速度偏好'}
                >
                  {speedChoices.map((mode) => {
                    const selected = effectiveSpeed === mode;
                    return (
                      <button
                        type="button"
                        key={mode}
                        role="radio"
                        aria-checked={selected}
                        data-speed-mode={mode}
                        className={`thinking-speed-btn${selected ? ' is-selected' : ''}`}
                        onClick={() => onSpeedChange(mode)}
                      >
                        {speedModeLabel(mode, en)}
                      </button>
                    );
                  })}
                </div>
                {normalizedUnavailableSpeed ? (
                  <div className="thinking-speed-status" role="status">
                    {en
                      ? `${speedModeLabel(normalizedUnavailableSpeed, true)} is unavailable; using Standard.`
                      : `原选 ${speedModeLabel(normalizedUnavailableSpeed, false)} 当前不可用，已回退标准`}
                  </div>
                ) : null}
                <div className="thinking-speed-note">
                  {en
                    ? 'Faster tiers may consume quota faster; applies to future sends.'
                    : '加速档可能更快消耗额度，作用于之后发送'}
                </div>
              </div>
            </div>
          ) : (
            <div
              ref={popupRef}
              className="model-menu"
              role="listbox"
              aria-label="选择思考强度"
            >
              {filteredOptions.map((s) => (
                <button
                  type="button"
                  key={s}
                  role="option"
                  aria-selected={s === value}
                  className={`model-option${s === value ? ' is-selected' : ''}`}
                  onClick={() => {
                    onChange(s);
                    setIsOpen(false);
                  }}
                >
                  <span className="model-option-label">{STRENGTH_LABELS[s] || s}</span>
                  <span className="model-option-sub">{STRENGTH_DESCRIPTIONS[s] || ''}</span>
                </button>
              ))}
            </div>
          )
        ) : null}
      </div>
    </div>
  );
}

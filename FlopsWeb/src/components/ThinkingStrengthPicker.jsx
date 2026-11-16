import { useEffect, useRef, useState } from 'react';

/**
 * 思考强度选择器：复用 ModelPicker 的视觉模式（trigger + popup menu），
 * 只在该模型实际支持 ≥1 个有粒度的强度档（adaptive / low / medium / high / xhigh / max / ultra）时显示。
 *
 * Props:
 *  - options: string[]  当前模型的 supported_thinking_strengths（来自后端 /models/config）
 *  - value:   string|null  当前选中的强度（null 视作回到"默认"）
 *  - onChange(strength)  用户选了某个强度
 */

const STRENGTH_LABELS = {
  adaptive: '自动',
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
  low: '少量思考',
  medium: '中等思考',
  high: '深度思考',
  xhigh: '更深入思考',
  max: '最高强度思考',
  ultra: '模型目录声明的 Ultra 思考档位',
  disabled: '不思考',
  enabled: '开启思考',
};

/** 仅保留有意义、可选择的强度档；过滤掉 "always-on (不可关)" 这种纯展示标签。 */
const KNOWN_STRENGTHS = ['adaptive', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'disabled'];
/** 显示阈值：至少要有一个"有粒度的"强度档（adaptive 或 low/medium/high/xhigh/max/ultra）。
 *  Qwen3 / DeepSeek 这种只有 enabled/disabled 的开关型不显示——server 自动决策已经足够。 */
const GRANULAR_STRENGTHS = ['adaptive', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'];

function filterStrengthOptions(options) {
  if (!Array.isArray(options)) return [];
  return KNOWN_STRENGTHS.filter((s) => options.includes(s));
}

export default function ThinkingStrengthPicker({ options, value, onChange, extraClassName = '' }) {
  const [isOpen, setIsOpen] = useState(false);
  const menuRef = useRef(null);
  const filteredOptions = filterStrengthOptions(options);
  const hasGranular =
    Array.isArray(options) && options.some((s) => GRANULAR_STRENGTHS.includes(s));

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

  if (!hasGranular || filteredOptions.length === 0) return null;

  const currentLabel = STRENGTH_LABELS[value] || '自动';
  const rowClassName = `model-row${extraClassName ? ` ${extraClassName}` : ''}`;

  return (
    <div className={rowClassName}>
      <div className="model-select-wrap" ref={menuRef}>
        <button
          type="button"
          className="model-trigger"
          onClick={() => setIsOpen((s) => !s)}
          aria-haspopup="listbox"
          aria-expanded={isOpen}
          title={`思考强度：${currentLabel}`}
        >
          <span className="model-value">思考·{currentLabel}</span>
          <svg
            viewBox="0 0 12 12"
            className={`model-chevron${isOpen ? ' is-open' : ''}`}
            aria-hidden="true"
          >
            <path d="M2.25 4.25L6 8L9.75 4.25" />
          </svg>
        </button>
        {isOpen ? (
          <div className="model-menu" role="listbox" aria-label="选择思考强度">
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
      </div>
    </div>
  );
}

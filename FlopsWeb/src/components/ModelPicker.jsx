import ModelCapabilityIcons from './ModelCapabilityIcons.jsx';

export default function ModelPicker({
  menuRef,
  isOpen,
  onOpenChange,
  selectedModel,
  selectedModelLabel,
  options,
  modelPriceReference,
  showModelPriceInDropdown,
  // 每个 model_id → 测出来的能力画像（嵌套形态）+ 可下发的思考强度档。两个 map 都由 /models/config 返回。
  modelCapabilitiesMap,
  modelThinkingStrengthsMap,
  onSelect,
  extraClassName = '',
}) {
  const rowClassName = `model-row${extraClassName ? ` ${extraClassName}` : ''}`;
  return (
    <div className={rowClassName}>
      <div className="model-select-wrap" ref={menuRef}>
        <button
          type="button"
          className="model-trigger"
          onClick={() => onOpenChange(!isOpen)}
          aria-haspopup="listbox"
          aria-expanded={isOpen}
        >
          <span className="model-value">{selectedModelLabel}</span>
          <svg
            viewBox="0 0 12 12"
            className={`model-chevron${isOpen ? ' is-open' : ''}`}
            aria-hidden="true"
          >
            <path d="M2.25 4.25L6 8L9.75 4.25" />
          </svg>
        </button>
        {isOpen ? (
          <div className="model-menu" role="listbox" aria-label="选择模型">
            {options.map((model) => {
              const priceRef = modelPriceReference[model.value];
              const priceLine =
                showModelPriceInDropdown && priceRef !== undefined
                  ? priceRef === 0
                    ? '免费'
                    : typeof priceRef === 'object' && priceRef != null
                      ? `入 $${priceRef.input} · 出 $${priceRef.output} /M`
                      : null
                  : null;
              const caps =
                modelCapabilitiesMap && typeof modelCapabilitiesMap === 'object'
                  ? modelCapabilitiesMap[model.value]
                  : null;
              const strengths =
                modelThinkingStrengthsMap && typeof modelThinkingStrengthsMap === 'object'
                  ? modelThinkingStrengthsMap[model.value]
                  : undefined;
              return (
                <button
                  key={model.value}
                  type="button"
                  className={`model-option${selectedModel === model.value ? ' is-selected' : ''}${priceLine ? ' has-price' : ''}`}
                  onClick={() => onSelect(model.value)}
                >
                  <span className="model-option-label">{model.label}</span>
                  <ModelCapabilityIcons
                    capabilities={caps}
                    supportedThinkingStrengths={strengths}
                    size={12}
                    className="model-option-caps"
                    compact
                  />
                  {priceLine ? <span className="model-option-price">{priceLine}</span> : null}
                </button>
              );
            })}
          </div>
        ) : null}
      </div>
    </div>
  );
}

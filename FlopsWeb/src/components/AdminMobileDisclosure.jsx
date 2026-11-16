import { useEffect, useId, useRef, useState } from 'react';

// Desktop keeps the existing content in flow; compact admin layouts expose it on demand.
export default function AdminMobileDisclosure({ label, children, className = '', popover = false, initiallyExpanded = false }) {
  const [expanded, setExpanded] = useState(initiallyExpanded);
  const id = useId();
  const root = useRef(null);
  const trigger = useRef(null);

  useEffect(() => {
    if (!expanded || !popover) return undefined;
    const outside = (event) => {
      if (!root.current?.contains(event.target)) setExpanded(false);
    };
    const escape = (event) => {
      if (event.key === 'Escape') {
        setExpanded(false);
        trigger.current?.focus();
      }
    };
    document.addEventListener('pointerdown', outside);
    document.addEventListener('keydown', escape);
    return () => {
      document.removeEventListener('pointerdown', outside);
      document.removeEventListener('keydown', escape);
    };
  }, [expanded, popover]);

  return (
    <div ref={root} className={`admin-mobile-disclosure ${expanded ? 'is-open' : ''} ${className}`}>
      <button ref={trigger} type="button" className="admin-mobile-disclosure-toggle"
        aria-expanded={expanded} aria-controls={id} onClick={() => setExpanded((value) => !value)}>
        <span>{label}</span><span aria-hidden="true">{expanded ? '▴' : '▾'}</span>
      </button>
      <div id={id} className="admin-mobile-disclosure-body">{children}</div>
    </div>
  );
}

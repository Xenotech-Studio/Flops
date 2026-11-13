import { useEffect, useId, useRef } from 'react';
import { X } from 'lucide-react';
import './PublicDrawer.css';

// Native modal behavior makes the page inert; Tab wraps between the sheet controls.
export default function PublicDrawer({ id, title, closeLabel, children, onClose, breakpoint = 900, className = '' }) {
  const dialogRef = useRef(null);
  const titleId = useId();

  const wrapFocus = (event) => {
    if (event.key !== 'Tab') return;
    const controls = [...event.currentTarget.querySelectorAll('a[href], button, input, select, textarea, [tabindex]')]
      .filter((element) => !element.disabled && element.tabIndex >= 0 && element.getClientRects().length);
    const first = controls[0];
    const last = controls[controls.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last?.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first?.focus();
    }
  };

  useEffect(() => {
    const dialog = dialogRef.current;
    const opener = document.activeElement;
    const scroller = dialog.closest('.intro-page, .docs-page, .downloads-page, .public-auth-page');
    const overflow = scroller?.style.overflow;
    if (scroller) scroller.style.overflow = 'hidden';
    dialog.showModal();
    const media = window.matchMedia(`(max-width: ${breakpoint}px)`);
    const onResize = () => { if (!media.matches) onClose(); };
    media.addEventListener('change', onResize);
    window.addEventListener('popstate', onClose);
    return () => {
      media.removeEventListener('change', onResize);
      window.removeEventListener('popstate', onClose);
      dialog.close();
      if (scroller) scroller.style.overflow = overflow;
      if (opener?.isConnected) opener.focus({ preventScroll: true });
    };
  }, [onClose, breakpoint]);

  return (
    <dialog id={id} ref={dialogRef} className={`public-drawer ${className}`} aria-labelledby={titleId}
      onKeyDown={wrapFocus}
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div className="public-drawer-panel">
        <div className="public-drawer-heading">
          <h2 id={titleId}>{title}</h2>
          <button type="button" className="public-drawer-close" aria-label={closeLabel} onClick={onClose}><X size={20} aria-hidden="true" /></button>
        </div>
        <div className="public-drawer-content">{children}</div>
      </div>
    </dialog>
  );
}

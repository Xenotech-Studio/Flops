import { useEffect, useId, useRef } from 'react'
import { createPortal } from 'react-dom'
import './ConfirmDialog.css'

/** Shared confirmation with nested-dialog focus and cancellation handling. */
export default function ConfirmDialog({
  isOpen, title = '确认', message, confirmText = '确定', cancelText = '取消',
  onConfirm, onCancel, children, busy = false, className = ''
}) {
  const dialog = useRef(null), cancel = useRef(null)
  const handlers = useRef({ onConfirm, onCancel, busy })
  const titleId = useId(), messageId = useId()
  useEffect(() => { handlers.current = { onConfirm, onCancel, busy } }, [onConfirm, onCancel, busy])
  useEffect(() => {
    if (!isOpen) return
    const previous = document.activeElement
    const candidate = previous?.closest?.('[role="dialog"],[role="alertdialog"]')
    // React/browser focus may already be inside this newly mounted dialog.
    // Only suspend a distinct parent, never make this dialog itself inert.
    const parent = candidate === dialog.current ? null : candidate
    const priorHidden = parent?.getAttribute('aria-hidden')
    const priorInert = parent?.getAttribute('inert')
    const overflow = document.body.style.overflow
    parent?.setAttribute('aria-hidden', 'true')
    parent?.setAttribute('inert', '')
    // A parent dialog owns its existing scroll lock, including when both unmount.
    const ownsScrollLock = overflow !== 'hidden'
    if (ownsScrollLock) document.body.style.overflow = 'hidden'
    cancel.current?.focus()
    const handleKey = event => {
      if (event.key === 'Escape') {
        event.preventDefault(); event.stopPropagation(); !handlers.current.busy && handlers.current.onCancel?.()
      } else if (event.key === 'Tab') {
        const items = [...(dialog.current?.querySelectorAll('button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])') || [])]
        const first = items[0], last = items.at(-1)
        if (event.shiftKey && (document.activeElement === first || !dialog.current?.contains(document.activeElement))) {
          event.preventDefault(); last?.focus()
        } else if (!event.shiftKey && (document.activeElement === last || !dialog.current?.contains(document.activeElement))) {
          event.preventDefault(); first?.focus()
        }
      }
    }
    document.addEventListener('keydown', handleKey, true)
    return () => {
      document.removeEventListener('keydown', handleKey, true)
      if (ownsScrollLock) document.body.style.overflow = overflow
      if (parent) {
        if (priorHidden === null) parent.removeAttribute('aria-hidden'); else parent.setAttribute('aria-hidden', priorHidden)
        if (priorInert === null) parent.removeAttribute('inert'); else parent.setAttribute('inert', priorInert)
      }
      if (previous?.isConnected && !previous.disabled) previous.focus?.()
    }
  }, [isOpen])
  if (!isOpen) return null
  return createPortal(
    <div className={`confirm-dialog-overlay ${className}`} onClick={event => {
      event.stopPropagation()
      if (event.target === event.currentTarget) !handlers.current.busy && handlers.current.onCancel?.()
    }} onKeyDown={event => event.stopPropagation()}>
      <div ref={dialog} className="confirm-dialog-modal" role="alertdialog" aria-modal="true"
        aria-labelledby={titleId} aria-describedby={message ? messageId : undefined} aria-busy={busy} tabIndex={-1}>
        <div className="confirm-dialog-header"><h3 id={titleId} className="confirm-dialog-title">{title}</h3></div>
        <div className="confirm-dialog-content">{message ? <p id={messageId} className="confirm-dialog-message">{message}</p> : null}{children}</div>
        <div className="confirm-dialog-footer">
          <button ref={cancel} type="button" disabled={busy} className="confirm-dialog-button confirm-dialog-button-cancel" onClick={() => !handlers.current.busy && handlers.current.onCancel?.()}>{cancelText}</button>
          <button type="button" disabled={busy} className="confirm-dialog-button confirm-dialog-button-confirm" onClick={() => !handlers.current.busy && handlers.current.onConfirm?.()}>{confirmText}</button>
        </div>
      </div>
    </div>, document.body
  )
}

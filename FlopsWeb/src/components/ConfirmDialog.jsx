import { useEffect, useId, useRef } from 'react'
import { createPortal } from 'react-dom'
import './ConfirmDialog.css'

/** Shared confirmation with nested-dialog focus and cancellation handling. */
export default function ConfirmDialog({
  isOpen, title = '确认', message, confirmText = '确定', cancelText = '取消',
  onConfirm, onCancel, className = ''
}) {
  const dialog = useRef(null), cancel = useRef(null)
  const handlers = useRef({ onConfirm, onCancel })
  const titleId = useId(), messageId = useId()
  useEffect(() => { handlers.current = { onConfirm, onCancel } }, [onConfirm, onCancel])
  useEffect(() => {
    if (!isOpen) return
    const previous = document.activeElement
    const parent = previous?.closest?.('[role="dialog"],[role="alertdialog"]')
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
        event.preventDefault(); event.stopPropagation(); handlers.current.onCancel?.()
      } else if (event.key === 'Tab') {
        const items = [...(dialog.current?.querySelectorAll('button:not(:disabled)') || [])]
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
      if (event.target === event.currentTarget) handlers.current.onCancel?.()
    }} onKeyDown={event => event.stopPropagation()}>
      <div ref={dialog} className="confirm-dialog-modal" role="alertdialog" aria-modal="true"
        aria-labelledby={titleId} aria-describedby={messageId} tabIndex={-1}>
        <div className="confirm-dialog-header"><h3 id={titleId} className="confirm-dialog-title">{title}</h3></div>
        <div className="confirm-dialog-content"><p id={messageId} className="confirm-dialog-message">{message}</p></div>
        <div className="confirm-dialog-footer">
          <button ref={cancel} type="button" className="confirm-dialog-button confirm-dialog-button-cancel" onClick={() => handlers.current.onCancel?.()}>{cancelText}</button>
          <button type="button" className="confirm-dialog-button confirm-dialog-button-confirm" onClick={() => handlers.current.onConfirm?.()}>{confirmText}</button>
        </div>
      </div>
    </div>, document.body
  )
}

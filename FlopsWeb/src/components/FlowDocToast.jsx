import React, { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import "./FlowDocToast.css";

/**
 * 响应 flowdoc-editor-core 派发的 CustomEvent('flowdoc-toast')，在桌面端显示短暂提示。
 */
export default function FlowDocToast({
  isOpen,
  message,
  type = "info",
  duration = 2200,
  onClose,
}) {
  const [visible, setVisible] = useState(false);

  useEffect(() => {
    if (!isOpen) {
      return undefined;
    }
    requestAnimationFrame(() => setVisible(true));
    const timer = setTimeout(() => {
      setVisible(false);
      setTimeout(() => onClose?.(), 300);
    }, duration);
    return () => clearTimeout(timer);
  }, [isOpen, message, duration, onClose]);

  if (!isOpen) return null;

  const kind = type === "success" || type === "error" ? type : "info";

  return createPortal(
    <div
      className={`flowdoc-toast-host flowdoc-toast-host--${kind} ${visible ? "flowdoc-toast-host--visible" : ""}`}
      role="status"
      aria-live="polite"
    >
      <div className="flowdoc-toast-host__content">{message}</div>
    </div>,
    document.body,
  );
}

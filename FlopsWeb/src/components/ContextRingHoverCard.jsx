import React, { useState, useRef, useLayoutEffect, useEffect } from "react";
import { createPortal } from "react-dom";
import ComposerContextRing from "./ComposerContextRing.jsx";

const HIDE_DELAY_MS = 240;

function findNextTabbableAfter(originEl) {
  if (typeof document === "undefined" || !originEl) return null;
  const selector = [
    "a[href]",
    "button:not([disabled])",
    "textarea:not([disabled])",
    "input:not([disabled])",
    "select:not([disabled])",
    '[tabindex]:not([tabindex="-1"])',
  ].join(",");
  const all = Array.from(document.querySelectorAll(selector)).filter((el) => {
    if (!(el instanceof HTMLElement)) return false;
    if (el.closest(".context-ring-hover-panel")) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 || rect.height > 0 || el === originEl;
  });
  const idx = all.indexOf(originEl);
  if (idx >= 0 && idx + 1 < all.length) {
    return all[idx + 1];
  }
  return null;
}

/**
 * 对话输入框右下角上下文环形进度及其可交互悬停卡片（含「立刻压缩」按钮）。
 * 支持鼠标移入卡片不消失（含间隙桥接）与完整键盘可达性（Focus 展开、Tab 进按钮、Esc 关闭）。
 */
export default function ContextRingHoverCard({
  ringPercent,
  hoverDetail,
  ariaLabel,
  scrollable = false,
  onScrollToSummary,
  canCompact = false,
  disabledReason = "",
  compactStatus = null,
  onCompactNow,
}) {
  const [open, setOpen] = useState(false);
  const [placedBelow, setPlacedBelow] = useState(false);
  const [panelStyle, setPanelStyle] = useState(null);
  const triggerRef = useRef(null);
  const panelRef = useRef(null);
  const compactBtnRef = useRef(null);
  const hideTimerRef = useRef(null);
  const blurTimerRef = useRef(null);
  const pointerInsideRef = useRef(false);
  const suppressFocusOpenRef = useRef(false);

  const isCompacting = compactStatus?.state === "running";
  const isButtonDisabled = !canCompact || isCompacting || typeof onCompactNow !== "function";
  const clickableTrigger = Boolean(scrollable && typeof onScrollToSummary === "function");

  const cancelHide = () => {
    if (hideTimerRef.current != null) {
      window.clearTimeout(hideTimerRef.current);
      hideTimerRef.current = null;
    }
    if (blurTimerRef.current != null) {
      window.clearTimeout(blurTimerRef.current);
      blurTimerRef.current = null;
    }
  };

  const isFocusWithinCard = () => {
    if (typeof document === "undefined") return false;
    const active = document.activeElement;
    if (!active) return false;
    return Boolean(
      triggerRef.current?.contains(active) || panelRef.current?.contains(active),
    );
  };

  const scheduleHide = () => {
    cancelHide();
    hideTimerRef.current = window.setTimeout(() => {
      hideTimerRef.current = null;
      if (pointerInsideRef.current || isFocusWithinCard()) return;
      setOpen(false);
    }, HIDE_DELAY_MS);
  };

  const handlePointerEnter = () => {
    pointerInsideRef.current = true;
    cancelHide();
    setOpen(true);
  };

  const handlePointerLeave = () => {
    pointerInsideRef.current = false;
    if (isFocusWithinCard()) return;
    scheduleHide();
  };

  const handleFocus = () => {
    cancelHide();
    if (suppressFocusOpenRef.current) {
      suppressFocusOpenRef.current = false;
      return;
    }
    setOpen(true);
  };

  const handleBlur = () => {
    if (blurTimerRef.current != null) window.clearTimeout(blurTimerRef.current);
    blurTimerRef.current = window.setTimeout(() => {
      blurTimerRef.current = null;
      if (!pointerInsideRef.current && !isFocusWithinCard()) {
        setOpen(false);
      }
    }, 30);
  };

  useLayoutEffect(() => {
    if (!open) {
      setPanelStyle(null);
      return;
    }
    const update = () => {
      const el = triggerRef.current;
      if (!el) return;
      const trigger = el.getBoundingClientRect();
      const margin = 8;
      const gap = 6;
      const panelEl = panelRef.current;
      if (!panelEl) {
        setPlacedBelow(false);
        setPanelStyle({
          position: "fixed",
          top: `${trigger.top - gap}px`,
          left: `${trigger.right}px`,
          transform: "translate(-100%, -100%)",
        });
        return;
      }
      const panel = panelEl.getBoundingClientRect();
      const above = trigger.top - gap - panel.height;
      const below = trigger.bottom + gap;
      const fitsAbove = above >= margin;
      const fitsBelow = below + panel.height <= window.innerHeight - margin;
      const useBelow = !fitsAbove && fitsBelow;
      let top = useBelow ? below : above;
      top = Math.max(margin, Math.min(top, window.innerHeight - margin - panel.height));
      const left = Math.max(
        margin,
        Math.min(trigger.right - panel.width, window.innerWidth - margin - panel.width),
      );
      setPlacedBelow((prev) => (prev === useBelow ? prev : useBelow));
      const nextStyle = {
        position: "fixed",
        top: `${Math.round(top)}px`,
        left: `${Math.round(left)}px`,
        transform: undefined,
      };
      setPanelStyle((prev) =>
        prev &&
        prev.top === nextStyle.top &&
        prev.left === nextStyle.left &&
        prev.transform === nextStyle.transform
          ? prev
          : nextStyle,
      );
    };
    update();
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(update) : null;
    if (triggerRef.current && ro) ro.observe(triggerRef.current);
    if (panelRef.current && ro) ro.observe(panelRef.current);
    window.addEventListener("scroll", update, true);
    window.addEventListener("resize", update);
    return () => {
      if (ro) ro.disconnect();
      window.removeEventListener("scroll", update, true);
      window.removeEventListener("resize", update);
    };
  }, [open, Boolean(panelStyle), hoverDetail, compactStatus?.state, compactStatus?.message, disabledReason, canCompact]);

  useEffect(() => {
    return () => {
      if (hideTimerRef.current != null) window.clearTimeout(hideTimerRef.current);
      if (blurTimerRef.current != null) window.clearTimeout(blurTimerRef.current);
    };
  }, []);

  const handleTriggerKeyDown = (e) => {
    if (e.key === "Escape" && open) {
      e.preventDefault();
      e.stopPropagation();
      pointerInsideRef.current = false;
      setOpen(false);
      return;
    }
    if (e.key === "Tab" && !e.shiftKey && open && compactBtnRef.current) {
      e.preventDefault();
      compactBtnRef.current.focus();
      return;
    }
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      if (!open) {
        setOpen(true);
        window.requestAnimationFrame(() => compactBtnRef.current?.focus());
        return;
      }
      if (clickableTrigger) {
        onScrollToSummary();
      } else {
        compactBtnRef.current?.focus();
      }
    }
  };

  const handlePanelKeyDown = (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      pointerInsideRef.current = false;
      suppressFocusOpenRef.current = true;
      setOpen(false);
      triggerRef.current?.focus();
    }
  };

  const handleCompactButtonKeyDown = (e) => {
    if (e.key === "Tab") {
      e.preventDefault();
      if (e.shiftKey) {
        triggerRef.current?.focus();
      } else {
        const nextEl = findNextTabbableAfter(triggerRef.current);
        pointerInsideRef.current = false;
        setOpen(false);
        if (nextEl) {
          nextEl.focus();
        } else {
          triggerRef.current?.blur();
        }
      }
      return;
    }
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      e.stopPropagation();
      if (!isButtonDisabled) {
        onCompactNow();
      }
    }
  };

  const handleCompactButtonClick = (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (isButtonDisabled) return;
    onCompactNow();
  };

  let statusText = "";
  let statusTone = "muted";
  if (isCompacting) {
    statusText = compactStatus?.message || "正在压缩当前对话上下文…";
    statusTone = "running";
  } else if (compactStatus?.state === "compacted") {
    statusText = compactStatus.message || "已完成上下文压缩";
    statusTone = "success";
  } else if (compactStatus?.state === "error") {
    statusText = compactStatus.message || "上下文压缩失败";
    statusTone = "error";
  } else if (compactStatus?.state === "noop") {
    statusText = compactStatus.message || "暂无可压缩的历史内容";
    statusTone = "muted";
  } else if (!canCompact && disabledReason) {
    statusText = disabledReason;
    statusTone = "muted";
  }

  return (
    <>
      <span
        ref={triggerRef}
        className={`usage-hover-tooltip-trigger chat-composer-context-ring-tooltip${
          clickableTrigger ? " usage-hover-tooltip-trigger--clickable" : ""
        }`}
        onMouseEnter={handlePointerEnter}
        onMouseLeave={handlePointerLeave}
        onFocus={handleFocus}
        onBlur={handleBlur}
        onClick={clickableTrigger ? onScrollToSummary : undefined}
        onKeyDown={handleTriggerKeyDown}
        role="button"
        tabIndex={0}
        aria-haspopup="dialog"
        aria-expanded={open}
        title={clickableTrigger ? "点击滚动到摘要位置" : undefined}
      >
        <span className="chat-composer-context-ring-pack">
          <span className="chat-composer-context-ring-sr-only">{ariaLabel}</span>
          <ComposerContextRing percent={ringPercent} />
        </span>
      </span>
      {open && panelStyle && typeof document !== "undefined"
        ? createPortal(
            <div
              ref={panelRef}
              className={`usage-hover-tooltip-panel context-ring-hover-panel${
                placedBelow ? " context-ring-hover-panel--below" : " context-ring-hover-panel--above"
              }`}
              style={panelStyle}
              role="dialog"
              aria-label="上下文用量与压缩"
              onMouseEnter={handlePointerEnter}
              onMouseLeave={handlePointerLeave}
              onFocus={handleFocus}
              onBlur={handleBlur}
              onKeyDown={handlePanelKeyDown}
            >
              <div className="context-ring-hover-detail">{hoverDetail}</div>
              <div className="context-ring-hover-footer">
                {statusText ? (
                  <div
                    className={`context-ring-compact-status context-ring-compact-status--${statusTone}`}
                    role="status"
                    aria-live="polite"
                  >
                    {statusText}
                  </div>
                ) : null}
                <div className="context-ring-compact-action-row">
                  <button
                    ref={compactBtnRef}
                    type="button"
                    className={`context-ring-compact-btn${
                      isButtonDisabled ? " context-ring-compact-btn--disabled" : ""
                    }${isCompacting ? " context-ring-compact-btn--busy" : ""}`}
                    aria-disabled={isButtonDisabled}
                    onClick={handleCompactButtonClick}
                    onKeyDown={handleCompactButtonKeyDown}
                  >
                    {isCompacting ? (
                      <span className="context-ring-compact-spinner" aria-hidden="true" />
                    ) : null}
                    <span>立刻压缩</span>
                  </button>
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

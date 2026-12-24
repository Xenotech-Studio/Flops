import React, { useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { CircleHelp } from "lucide-react";
import "./ModelCapabilityIcons.css";
import {
  CURRENT_SESSION_DRAFTS_HELP_TEXT,
  DEFAULT_DRAFT_AGENT_NAME,
  buildCurrentSessionDraftsHelpText,
  normalizeDraftTooltipAgentName,
} from "./currentSessionDraftsHelpText.js";

export {
  CURRENT_SESSION_DRAFTS_HELP_TEXT,
  DEFAULT_DRAFT_AGENT_NAME,
  buildCurrentSessionDraftsHelpText,
  normalizeDraftTooltipAgentName,
};

/**
 * 聊天文档侧栏「本对话草稿区」标题右侧的低调问号说明按钮。
 *
 * - 支持鼠标 hover 与键盘 Tab 聚焦（Escape 可关闭）；
 * - tooltip 经 portal 挂到 document.body 并按视口边界夹紧，避免被窄侧栏或滚动容器裁剪；
 * - 点击/触摸/按键均阻止冒泡，不会触发父级文件夹行折叠；
 * - 实时跟随当前对话所选 Agent 名称（缺省 Flops）。
 */
export default function CurrentSessionDraftsHelpHint({
  agentName = "",
  text,
  label = "本对话草稿区说明",
}) {
  const resolvedText =
    typeof text === "string" && text.trim()
      ? text
      : buildCurrentSessionDraftsHelpText(agentName);
  const anchorRef = useRef(null);
  const tipRef = useRef(null);
  const tipId = useId();
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const [position, setPosition] = useState(null);
  const open = hovered || focused;

  useLayoutEffect(() => {
    if (!open || !anchorRef.current || !tipRef.current) {
      setPosition(null);
      return undefined;
    }
    const place = () => {
      if (!anchorRef.current || !tipRef.current) return;
      const a = anchorRef.current.getBoundingClientRect();
      const t = tipRef.current.getBoundingClientRect();
      const margin = 8;
      const vw = typeof window !== "undefined" ? window.innerWidth : 1024;
      const vh = typeof window !== "undefined" ? window.innerHeight : 768;
      const left = Math.max(margin, Math.min(a.left + a.width / 2 - t.width / 2, vw - t.width - margin));
      const above = a.top - t.height - 6;
      const top = Math.max(margin, Math.min(above >= margin ? above : a.bottom + 6, vh - t.height - margin));
      setPosition({ left, top });
    };
    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(place);
    observer?.observe(tipRef.current);
    observer?.observe(anchorRef.current);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
      observer?.disconnect();
    };
  }, [open, resolvedText]);

  return (
    <>
      <button
        ref={anchorRef}
        type="button"
        className="cowriter-flowdoc-drafts-help-btn"
        data-drafts-help-trigger="true"
        aria-label={label}
        aria-describedby={open ? tipId : undefined}
        onMouseEnter={() => setHovered(true)}
        onMouseLeave={() => setHovered(false)}
        onFocus={() => setFocused(true)}
        onBlur={() => setFocused(false)}
        onPointerDown={(e) => {
          e.stopPropagation();
        }}
        onMouseDown={(e) => {
          e.stopPropagation();
        }}
        onClick={(e) => {
          e.preventDefault();
          e.stopPropagation();
        }}
        onKeyDown={(e) => {
          e.stopPropagation();
          if (open && e.key === "Escape" && !e.isComposing && e.keyCode !== 229) {
            e.preventDefault();
            setHovered(false);
            setFocused(false);
          }
        }}
      >
        <CircleHelp size={13} strokeWidth={1.9} aria-hidden />
      </button>
      {open && typeof document !== "undefined"
        ? createPortal(
            <div
              ref={tipRef}
              id={tipId}
              role="tooltip"
              data-drafts-help-tooltip="true"
              className="cap-icon-tooltip cowriter-flowdoc-drafts-help-tooltip"
              style={{
                left: position?.left ?? 0,
                top: position?.top ?? 0,
                transform: "none",
                visibility: position ? "visible" : "hidden",
              }}
            >
              {resolvedText}
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

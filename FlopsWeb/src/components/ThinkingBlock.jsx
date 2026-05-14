import { useState, useEffect, useRef } from 'react';
import { Brain } from 'lucide-react';

import './ThinkingBlock.css';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';

// 「短思考」阈值：闭合后耗时低于该值且用户开启了隐藏选项，则整块不渲染。
// 经验值——3 秒以内的思考通常对回答理解没什么增益，主要是干扰阅读。
const SHORT_THINKING_HIDE_SEC = 3;

export default function ThinkingBlock({ block }) {
  const content = typeof block?.content === 'string' ? block.content : '';
  const closed = !!block?.closed;
  const { hideShortThinking } = useDisplaySettings();
  // 流式时默认展开（但 body 限高滚动）；结束后默认折叠为一行小字
  const [open, setOpen] = useState(!closed);
  const prevClosedRef = useRef(closed);
  const streamingBodyRef = useRef(null);

  useEffect(() => {
    if (!prevClosedRef.current && closed) {
      setOpen(false);
    }
    prevClosedRef.current = closed;
  }, [closed]);

  // 流式过程中：每次 content 变化都把限高容器滚到底，对齐主流 LLM 思考预览的体验
  useEffect(() => {
    if (!closed && open && streamingBodyRef.current) {
      const el = streamingBodyRef.current;
      el.scrollTop = el.scrollHeight;
    }
  }, [content, closed, open]);

  const seconds = (() => {
    // 反序列化路径：server 持久化的 reasoning_seconds 已经塞到 block.seconds，
    // 跨刷新 / 切会话仍能拿到。优先用它。
    if (typeof block?.seconds === 'number' && block.seconds > 0) {
      return Math.round(block.seconds * 10) / 10;
    }
    // 流式当下路径：用前端记的时间戳现算
    if (!block?.startedAt) return null;
    const end = block.endedAt || (closed ? Date.now() : null);
    if (!end) return null;
    const s = Math.max(0, Math.round((end - block.startedAt) / 100) / 10);
    return s;
  })();

  // 老数据没有 reasoning_seconds、也没有 startedAt/endedAt（早期持久化没存时长）：
  // 这时只剩"思考过程文本"而无任何时长信息，干脆整块不渲染（避免出现孤零零的"Thought"行）。
  if (closed && seconds == null) {
    return null;
  }
  // 隐藏短思考：用户偏好开启时，闭合且耗时 < 阈值的整块不显示。流式（!closed）始终保留，
  // 让用户在等模型时仍能看到「Thinking...」进度，等真正闭合后再决定是否藏起来。
  if (closed && hideShortThinking && typeof seconds === 'number' && seconds < SHORT_THINKING_HIDE_SEC) {
    return null;
  }

  const formatSeconds = (s) => {
    if (s == null) return null;
    return s < 10 ? s.toFixed(1) : Math.round(s).toString();
  };
  const sText = formatSeconds(seconds);
  const label = closed
    ? sText != null
      ? `Thought for ${sText} s`
      : 'Thought'
    : sText != null && seconds > 0
      ? `Thinking for ${sText} s`
      : 'Thinking';

  return (
    <div className={`thinking-block ${open ? 'open' : 'closed'} ${closed ? 'done' : 'live'}`}>
      <button
        type="button"
        className="thinking-block-toggle"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
      >
        <Brain className="thinking-block-icon" size={12} aria-hidden="true" />
        <span className="thinking-block-label">{label}</span>
      </button>
      {open && content && (
        <div
          ref={streamingBodyRef}
          className={`thinking-block-body${closed ? '' : ' streaming'}`}
        >
          {content}
        </div>
      )}
    </div>
  );
}

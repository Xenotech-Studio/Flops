import { useState, useCallback } from 'react';
import { formatMessageTime } from '../flops-chat-ui';

/** runtime_seconds → 紧凑文案（<60s 显示秒，否则分秒） */
export function formatTaskRuntime(sec) {
  const n = typeof sec === 'number' ? sec : Number(sec);
  if (!Number.isFinite(n) || n < 0) return null;
  if (n < 60) return `${Math.round(n)}s`;
  const m = Math.floor(n / 60);
  const s = Math.round(n % 60);
  return s ? `${m}m${s}s` : `${m}m`;
}

function CopyIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
      <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
    </svg>
  );
}
function CopiedCheckIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <polyline points="20 6 9 17 4 12" />
    </svg>
  );
}
function ReplayIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <polyline points="1 4 1 10 7 10" />
      <path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10" />
    </svg>
  );
}

function TaskEventField({ label, value, mono }) {
  if (value == null || value === '') return null;
  return (
    <div className="task-event-field">
      <span className="task-event-key">{label}</span>
      <span className={mono ? 'task-event-val task-event-val--mono' : 'task-event-val'}>
        {String(value)}
      </span>
    </div>
  );
}

/**
 * 后台任务完成事件卡片。
 * - variant='trigger'（agent 空闲被它唤醒、自成一轮）：排版对齐用户消息——右对齐、黑底气泡、
 *   同 max-width、顶部时间、底部小操作按钮（复制 / 重新处理）。
 * - variant='injection'（agent 工作期间穿插）：保持灰色全宽 inline 条。
 */
export default function TaskEventCard({
  taskEvent,
  content,
  onReprocess,
  reprocessDisabled,
  variant = 'injection',
}) {
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  const ev = taskEvent || {};
  const status = String(ev.status || 'exited').trim();
  const exitCode = ev.exit_code;
  const failed =
    (status !== 'completed' && status !== 'exited') ||
    (typeof exitCode === 'number' && exitCode !== 0);
  const desc = typeof ev.description === 'string' ? ev.description.trim() : '';
  const runtime = formatTaskRuntime(ev.runtime_seconds);
  const tail = typeof ev.log_tail === 'string' ? ev.log_tail.trim() : '';
  const summary = [exitCode != null ? `${status} (exit_code=${exitCode})` : status, runtime]
    .filter(Boolean)
    .join(' · ');
  const logVal = ev.log_path
    ? `${ev.log_path}${typeof ev.log_size_bytes === 'number' ? ` (${ev.log_size_bytes} bytes)` : ''}`
    : '';

  const copyText =
    typeof content === 'string' && content.trim()
      ? content
      : `后台任务完成 ${desc} ${summary}`.trim();
  const handleCopy = useCallback(async () => {
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(copyText);
      } else {
        const ta = document.createElement('textarea');
        ta.value = copyText;
        ta.style.position = 'fixed';
        ta.style.left = '-9999px';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        document.body.removeChild(ta);
      }
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      /* ignore */
    }
  }, [copyText]);

  const head = (
    <button
      type="button"
      className={variant === 'trigger' ? 'task-event-head task-event-head--trigger' : 'task-event-head'}
      onClick={() => setOpen((v) => !v)}
      aria-expanded={open}
      title={desc || '后台任务完成'}
    >
      <span className="task-event-dot" aria-hidden="true" />
      <span className="task-event-title">后台任务完成</span>
      <span className="task-event-desc">{desc}</span>
      <span className="task-event-status">{summary}</span>
      <span
        className={open ? 'task-event-caret task-event-caret--open' : 'task-event-caret'}
        aria-hidden="true"
      >
        ⌄
      </span>
    </button>
  );

  const body = open ? (
    <div className={variant === 'trigger' ? 'task-event-body task-event-body--trigger' : 'task-event-body'}>
      <TaskEventField label="task_id" value={ev.task_id} mono />
      <TaskEventField label="command" value={ev.command} mono />
      <TaskEventField label="cwd" value={ev.cwd} mono />
      <TaskEventField label="log" value={logVal} mono />
      <TaskEventField label="device_id" value={ev.device_id} mono />
      <TaskEventField label="ended_at" value={ev.ended_at} />
      {tail ? (
        <div className="task-event-tailwrap">
          <span className="task-event-key">
            输出片段（log 尾部）{ev.log_tail_truncated ? ' · 已截断' : ''}
          </span>
          <pre className="task-event-tail">{tail}</pre>
        </div>
      ) : null}
      <div className="task-event-hint">完整输出用 local_read_file 读 log 路径（支持 offset/limit 分页）。</div>
    </div>
  ) : null;

  // 触发：对齐用户消息排版（右对齐 / 黑底 / 同 max-width / 顶部时间 / 底部小操作按钮）
  if (variant === 'trigger') {
    const timeStr = ev.ended_at ? formatMessageTime(ev.ended_at) : '';
    return (
      <div className="user-bubble-wrap task-event-trigger-wrap">
        {timeStr ? <div className="user-message-time">{timeStr}</div> : null}
        <div
          className={
            failed
              ? 'bubble user-bubble task-event-trigger-bubble task-event-trigger-bubble--failed'
              : 'bubble user-bubble task-event-trigger-bubble'
          }
        >
          {head}
          {body}
        </div>
        <div className="user-bubble-toolbar" aria-label="后台任务操作">
          <button
            type="button"
            className="markdown-copy-btn"
            onClick={() => void handleCopy()}
            title={copied ? '已复制' : '复制'}
            aria-label={copied ? '已复制' : '复制后台任务详情'}
          >
            {copied ? <CopiedCheckIcon /> : <CopyIcon />}
          </button>
          {typeof onReprocess === 'function' ? (
            <button
              type="button"
              className="markdown-copy-btn"
              onClick={onReprocess}
              disabled={!!reprocessDisabled}
              title="重新处理"
              aria-label="重新处理该后台事件"
            >
              <ReplayIcon />
            </button>
          ) : null}
        </div>
      </div>
    );
  }

  // 穿插：保持灰色全宽 inline
  return (
    <div className={failed ? 'task-event-row task-event-row--failed' : 'task-event-row'}>
      {head}
      {body}
    </div>
  );
}

import { useCallback, useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { AgentToolBlocks } from '../flops-chat-ui';
import { withClientInstanceHeader } from '../utils/clientInstance.js';
import './SubagentViewModal.css';

const API_BASE = '/api';

function deriveStatusBadge(data) {
  if (!data) return null;
  const running = Boolean(data.is_running);
  const s = String(data.subagent_status || '').trim().toLowerCase();
  if (running) {
    return { label: '运行中', cls: 'subagent-view-status-badge--running', dot: true };
  }
  if (s === 'archived') {
    return { label: '已归档', cls: '', dot: false };
  }
  if (s === 'completed' || s === 'done' || s === 'finished' || s === 'succeeded') {
    return { label: '已完成', cls: 'subagent-view-status-badge--done', dot: false };
  }
  // 未知/未运行：给一个中性完成态
  if (s) return { label: '已完成', cls: 'subagent-view-status-badge--done', dot: false };
  return null;
}

/**
 * 查看子 agent 子对话弹窗。
 * @param {object} props
 * @param {boolean} props.open
 * @param {() => void} props.onClose
 * @param {string} props.parentConversationId — 当前（父）对话 id，端点路径参数
 * @param {string} props.targetSessionId — 子对话（子 agent）id
 * @param {string} [props.title]
 * @param {() => Record<string,string>} props.getAuthHeaders
 * @param {(conversationId: string) => Promise<string|null>} [props.makeKConvWire]
 *   为指定对话（此处传父对话 id）生成 k_conv_wire（父对话 K_conv 用 transport.pub 包好）；
 *   加密子对话必须带它才能解锁，否则返回 needs_authorization。
 */
export default function SubagentViewModal({
  open,
  onClose,
  parentConversationId,
  targetSessionId,
  title,
  getAuthHeaders,
  makeKConvWire,
}) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [data, setData] = useState(null);

  const fetchView = useCallback(async () => {
    if (!parentConversationId || !targetSessionId) return;
    setLoading(true);
    setError('');
    try {
      const body = { target: targetSessionId, limit: 30 };
      // 加密子对话解锁：为父对话生成 k_conv_wire（父对话自己的 K_conv 用 transport.pub 包好）。
      if (typeof makeKConvWire === 'function') {
        try {
          const wire = await makeKConvWire(parentConversationId);
          if (wire) body.k_conv_wire = wire;
        } catch (e) {
          // 明文子对话不带 wire 也能读；加密的会回 needs_authorization。
          // eslint-disable-next-line no-console
          console.warn('[subagent_view] make k_conv_wire failed:', e?.message || e);
        }
      }
      const res = await fetch(
        `${API_BASE}/conversations/${encodeURIComponent(parentConversationId)}/subagent_view`,
        {
          method: 'POST',
          headers: withClientInstanceHeader({
            ...(typeof getAuthHeaders === 'function' ? getAuthHeaders() : {}),
            'Content-Type': 'application/json',
          }),
          body: JSON.stringify(body),
        },
      );
      let json = null;
      try {
        json = await res.json();
      } catch {
        json = null;
      }
      if (!res.ok) {
        const detail = (json && (json.error || json.detail)) || '';
        throw new Error(detail || `加载子对话失败 (${res.status})`);
      }
      if (!json || json.success === false) {
        throw new Error((json && json.error) || '加载子对话失败');
      }
      setData(json);
    } catch (e) {
      setError(e?.message || String(e));
      setData(null);
    } finally {
      setLoading(false);
    }
  }, [parentConversationId, targetSessionId, getAuthHeaders, makeKConvWire]);

  // 打开时拉取；关闭时清空状态
  useEffect(() => {
    if (!open) {
      setData(null);
      setError('');
      setLoading(false);
      return;
    }
    fetchView();
  }, [open, fetchView]);

  // ESC 关闭
  useEffect(() => {
    if (!open) return undefined;
    function onKey(e) {
      if (e.key === 'Escape') onClose();
    }
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;

  const badge = deriveStatusBadge(data);
  const locked = data && data.status === 'needs_authorization';
  const messages = data && Array.isArray(data.messages) ? data.messages : [];
  const headerTitle = String(title || (data && data.title) || '子对话').trim() || '子对话';

  const body = (
    <div className="subagent-view-modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="subagent-view-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="subagent-view-modal-title"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="subagent-view-modal-header">
          <h2 id="subagent-view-modal-title" title={headerTitle}>
            {headerTitle}
          </h2>
          {badge ? (
            <span className={`subagent-view-status-badge ${badge.cls}`}>
              {badge.dot ? <span className="subagent-view-status-dot" /> : null}
              {badge.label}
            </span>
          ) : null}
          <button
            type="button"
            className="subagent-view-refresh"
            onClick={fetchView}
            disabled={loading}
          >
            {loading ? '刷新中…' : '刷新'}
          </button>
          <button
            type="button"
            className="subagent-view-modal-close"
            onClick={onClose}
            aria-label="关闭"
          >
            ×
          </button>
        </div>

        <div className="subagent-view-modal-body">
          {loading && !data ? (
            <div className="subagent-view-state">
              <span className="subagent-view-spinner" />
              加载子对话…
            </div>
          ) : error ? (
            <div className="subagent-view-state subagent-view-state--error">{error}</div>
          ) : locked ? (
            <div className="subagent-view-locked">
              该加密子对话需在对话中授权后才能查看。
            </div>
          ) : (
            <>
              {typeof data?.message_count === 'number' || typeof data?.returned === 'number' ? (
                <p className="subagent-view-meta">
                  {typeof data?.returned === 'number' ? `显示 ${data.returned} 条` : ''}
                  {typeof data?.message_count === 'number'
                    ? `${typeof data?.returned === 'number' ? ' / ' : ''}共 ${data.message_count} 条`
                    : ''}
                </p>
              ) : null}
              {messages.length === 0 ? (
                <div className="subagent-view-state">暂无消息。</div>
              ) : (
                // 复用工具卡展开态的呈现：每条消息装进 .cursor-agent-reply 容器 + 回答/提问 label，
                // 内容走与卡片同一个 AgentToolBlocks（.agent-subblock-text + MarkdownContent），视觉一致。
                <div className="subagent-view-thread cursor-agent-card-body">
                  {messages.map((m, idx) => {
                    const role = m && m.role === 'user' ? 'user' : 'assistant';
                    const content = m && typeof m.content === 'string' ? m.content : '';
                    return (
                      <div
                        key={`sav-msg-${idx}`}
                        className={`subagent-view-turn subagent-view-turn--${role} cursor-agent-reply`}
                      >
                        <span className="cursor-agent-reply-label">
                          {role === 'user' ? '提问' : '回答'}
                        </span>
                        <div className="cursor-agent-reply-body">
                          <AgentToolBlocks
                            blocks={[{ type: 'text', content }]}
                            conversationId={parentConversationId}
                            cardKeyPrefix={`sav-${idx}`}
                          />
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
              {data?.is_running ? (
                <div className="subagent-view-thinking">
                  <span className="subagent-view-thinking-dot" />
                  思考中…
                </div>
              ) : null}
            </>
          )}
        </div>
      </div>
    </div>
  );

  return createPortal(body, document.body);
}

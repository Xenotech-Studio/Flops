import { useCallback, useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  ToolBlockRenderer,
  ChatMessageList,
  ConversationIdContext,
  ToolCardDiagContext,
} from '../flops-chat-ui';
import { rawMessagesToLocal } from '../utils/messageTransform.js';
import { withClientInstanceHeader } from '../utils/clientInstance.js';
import ThinkingBlock from './ThinkingBlock.jsx';
import './SubagentViewModal.css';

const API_BASE = '/api';

/**
 * claude / cursor 执行端子对话：executor get_session 结果已经带 agent_blocks，
 * 直接塞进 result 交给工具卡，无需 message→block 转换。
 * arguments.agent_type 必须是真实类型（claude/cursor），卡片才会显示 Claude Code / Cursor 标签。
 */
function buildExecutorSubagentBlock(data, sessionId, agentType) {
  const result = {
    session_id: sessionId,
    agent_blocks: Array.isArray(data?.agent_blocks) ? data.agent_blocks : [],
  };
  if (data && typeof data.model === 'string' && data.model) result.model = data.model;
  return {
    type: 'tool',
    tool_name: 'subagent_start',
    index: 0,
    status: data && data.running ? 'running' : 'completed',
    arguments: JSON.stringify({
      agent_type: agentType,
      prompt: String((data && data.prompt_preview) || ''),
      session_id: sessionId,
    }),
    result,
  };
}

/**
 * 查看子 agent 子对话弹窗。弹窗本身退化为纯容器（遮罩 + 关闭按钮），内容本体是复用的工具卡。
 * @param {object} props
 * @param {boolean} props.open
 * @param {() => void} props.onClose
 * @param {string} props.parentConversationId — 当前（父）对话 id，端点路径参数
 * @param {string} props.targetSessionId — 子对话（子 agent）id
 * @param {() => Record<string,string>} props.getAuthHeaders
 * @param {(conversationId: string) => Promise<string|null>} [props.makeKConvWire]
 */
export default function SubagentViewModal({
  open,
  onClose,
  parentConversationId,
  targetSessionId,
  agentType = 'flops',
  deviceId,
  cwd,
  getAuthHeaders,
  makeKConvWire,
}) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [data, setData] = useState(null);

  const isExecutor = agentType === 'claude' || agentType === 'cursor';

  const fetchView = useCallback(async () => {
    if (!parentConversationId || !targetSessionId) return;
    setLoading(true);
    setError('');
    try {
      const baseHeaders = withClientInstanceHeader({
        ...(typeof getAuthHeaders === 'function' ? getAuthHeaders() : {}),
        'Content-Type': 'application/json',
      });
      if (isExecutor) {
        // claude / cursor：走执行端 get_session 端点，无需 k_conv_wire。
        const res = await fetch(
          `${API_BASE}/conversations/${encodeURIComponent(
            parentConversationId,
          )}/executor_subagent_view`,
          {
            method: 'POST',
            headers: baseHeaders,
            body: JSON.stringify({
              session_id: targetSessionId,
              agent_type: agentType,
              device_id: deviceId || undefined,
              cwd: cwd || undefined,
            }),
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
        if (!json || (json.ok === false && json.success !== true)) {
          throw new Error((json && (json.error || json.detail)) || '加载子对话失败');
        }
        setData(json);
        return;
      }

      // flops：原有行为（subagent_view + k_conv_wire）。
      const body = { target: targetSessionId, limit: 30 };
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
          headers: baseHeaders,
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
  }, [
    parentConversationId,
    targetSessionId,
    agentType,
    deviceId,
    cwd,
    isExecutor,
    getAuthHeaders,
    makeKConvWire,
  ]);

  useEffect(() => {
    if (!open) {
      setData(null);
      setError('');
      setLoading(false);
      return;
    }
    fetchView();
  }, [open, fetchView]);

  useEffect(() => {
    if (!open) return undefined;
    function onKey(e) {
      if (e.key === 'Escape') onClose();
    }
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  const locked = data && data.status === 'needs_authorization';
  // claude / cursor：仍走真正的工具卡（executor get_session → agent_blocks）。
  const fakeBlock = useMemo(() => {
    if (!data || locked || !isExecutor) return null;
    return buildExecutorSubagentBlock(data, targetSessionId, agentType);
  }, [data, locked, isExecutor, agentType, targetSessionId]);

  // flops：用普通对话消息渲染器渲染子对话（raw OpenAI messages → 本地气泡）。
  const flopsMessages = useMemo(() => {
    if (!data || locked || isExecutor) return null;
    const raw = Array.isArray(data.messages_full)
      ? data.messages_full
      : Array.isArray(data.messages)
        ? data.messages
        : [];
    const local = rawMessagesToLocal(raw);
    // 临时诊断（dev 控制台）：定位「工具卡不显示」断点——看 messages_full 是否到手、含几条 tool_calls、
    // 转换后拼出几个 tool 块。三值可判：无 messages_full→服务端/响应问题；有但 toolBlocks=0→数据问题；
    // toolBlocks>0 却不显示→ChatMessageList 陈旧。诊断完删。
    try {
      const toolCallMsgs = raw.filter((m) => Array.isArray(m && m.tool_calls) && m.tool_calls.length).length;
      const toolBlocks = local.reduce(
        (n, m) => n + ((m && m.blocks ? m.blocks : []).filter((b) => b && b.type === 'tool').length),
        0,
      );
      // eslint-disable-next-line no-console
      console.debug('[subagent_view diag]', {
        hasMessagesFull: Array.isArray(data.messages_full),
        rawCount: raw.length,
        toolCallMsgs,
        toolBlocks,
      });
    } catch { /* noop */ }
    return local;
  }, [data, locked, isExecutor]);

  if (!open) return null;

  const agentLabel = agentType === 'claude' ? 'Claude' : agentType === 'cursor' ? 'Cursor' : 'Flops';
  const running = isExecutor ? Boolean(data && data.running) : Boolean(data && data.is_running);
  const sidShort = String(targetSessionId || '').slice(0, 8);
  const subtitleParts = [];
  if (sidShort) subtitleParts.push(`会话 ${sidShort}`);
  if (data && !locked) subtitleParts.push(running ? '运行中' : '已完成');

  const body = (
    <div className="subagent-view-modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="subagent-view-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="subagent-view-modal-title"
        onClick={(e) => e.stopPropagation()}
      >
        <header className="subagent-view-modal-header">
          <div className="subagent-view-modal-header-main">
            <h2 id="subagent-view-modal-title">{`${agentLabel} 子对话`}</h2>
            {subtitleParts.length ? (
              <div className="subagent-view-modal-subtitle">{subtitleParts.join(' · ')}</div>
            ) : null}
          </div>
          <div className="subagent-view-modal-actions">
            <button
              type="button"
              className="subagent-view-refresh"
              onClick={fetchView}
              disabled={loading}
              title="刷新"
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
        </header>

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
          ) : fakeBlock ? (
            // claude / cursor：复用真正的工具卡组件，以完全展开态渲染，视觉与主对话里展开的子 agent 卡一致。
            <div className="tool-cards-wrap">
              <ToolBlockRenderer
                block={fakeBlock}
                cardKey={`subagent-view-${targetSessionId}`}
                conversationId={targetSessionId}
                toolCardViewMode={{}}
                setToolCardMode={() => {}}
                stickyExpandVisibleByKey={{}}
                fileCardScrollRefs={{}}
                onSafetyDecision={() => {}}
                submittingSafetyReviewId={null}
                onAuthorizationDecision={() => {}}
                submittingAuthorizationId={null}
                defaultExpanded
              />
            </div>
          ) : flopsMessages && flopsMessages.length ? (
            // flops：普通对话消息渲染器渲染子对话（与主对话消息流一致）；弹窗 body 已有实底背景，直接渲染。
            <ConversationIdContext.Provider value={targetSessionId || ''}>
              <ToolCardDiagContext.Provider value={() => undefined}>
                <ChatMessageList
                  messages={flopsMessages}
                  assistantLabel="Flops"
                  renderThinkingBlock={(block) => <ThinkingBlock block={block} />}
                  conversationId={targetSessionId}
                  toolCardViewMode={{}}
                  setToolCardMode={() => {}}
                  stickyExpandVisibleByKey={{}}
                  fileCardScrollRefs={{}}
                  onSafetyDecision={() => {}}
                  submittingSafetyReviewId={null}
                  onAuthorizationDecision={() => {}}
                  submittingAuthorizationId={null}
                  hideEmptyPlaceholder
                />
              </ToolCardDiagContext.Provider>
            </ConversationIdContext.Provider>
          ) : (
            <div className="subagent-view-state">暂无消息。</div>
          )}
        </div>
      </div>
    </div>
  );

  return createPortal(body, document.body);
}

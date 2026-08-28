import { useCallback, useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { ToolBlockRenderer } from '../flops-chat-ui';
import { withClientInstanceHeader } from '../utils/clientInstance.js';
import './SubagentViewModal.css';

const API_BASE = '/api';

/**
 * 把 subagent_view 读到的子对话数据适配成一个「subagent_start 工具调用 block」，
 * 交给真正的工具卡（ToolBlockRenderer → SubagentCard/CursorAgentCard）以完全展开态渲染，
 * 与主对话流里展开的子 agent 卡完全一致（标题/状态徽章/提问/回答/AgentToolBlocks 全套）。
 *
 * 映射：提问 = 首条 user 消息（子对话初始任务）；回答 = 其余消息转成 agent_blocks 文本块，
 * 后续 user 追问用 markdown 小标题标注。
 */
function buildSubagentBlock(data, sessionId) {
  const messages = Array.isArray(data?.messages) ? data.messages : [];
  let prompt = '';
  let rest = messages;
  if (messages.length && messages[0] && messages[0].role === 'user') {
    prompt = String(messages[0].content || '');
    rest = messages.slice(1);
  } else {
    prompt = String((data && data.prompt_preview) || '');
  }
  const agentBlocks = rest.map((m) => ({
    type: 'text',
    content:
      m && m.role === 'user'
        ? `\n\n**· 追问 ·**\n\n${String(m.content || '')}`
        : String((m && m.content) || ''),
  }));
  const result = { session_id: sessionId, agent_blocks: agentBlocks };
  if (data && typeof data.model === 'string' && data.model) result.model = data.model;
  return {
    type: 'tool',
    tool_name: 'subagent_start',
    index: 0,
    status: data && data.is_running ? 'running' : 'completed',
    arguments: JSON.stringify({ agent_type: 'flops', prompt, session_id: sessionId }),
    result,
  };
}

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
  const fakeBlock = useMemo(() => {
    if (!data || locked) return null;
    return isExecutor
      ? buildExecutorSubagentBlock(data, targetSessionId, agentType)
      : buildSubagentBlock(data, targetSessionId);
  }, [data, locked, isExecutor, agentType, targetSessionId]);

  if (!open) return null;

  const body = (
    <div className="subagent-view-modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="subagent-view-shell"
        role="dialog"
        aria-modal="true"
        aria-label="子对话内容"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="subagent-view-shell-controls">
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

        <div className="subagent-view-shell-body">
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
            // 复用真正的工具卡组件：以完全展开态渲染，视觉与主对话里展开的子 agent 卡一致。
            <div className="tool-cards-wrap subagent-view-card-host">
              <ToolBlockRenderer
                block={fakeBlock}
                cardKey={`subagent-view-${targetSessionId}`}
                conversationId={targetSessionId}
                defaultExpanded
              />
            </div>
          ) : (
            <div className="subagent-view-state">暂无消息。</div>
          )}
        </div>
      </div>
    </div>
  );

  return createPortal(body, document.body);
}

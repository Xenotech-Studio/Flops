import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ExternalLink } from 'lucide-react';
import {
  ChatMessageList,
  ConversationIdContext,
  ToolCardDiagContext,
} from '../flops-chat-ui';
import { adaptSubagentView } from '../utils/subagentViewAdapter.js';
import { withClientInstanceHeader } from '../utils/clientInstance.js';
import ThinkingBlock from './ThinkingBlock.jsx';
import ProviderActivity from './ProviderActivity.jsx';
import './SubagentViewModal.css';

const API_BASE = '/api';
const EMPTY_OBJECT = Object.freeze({});
const NOOP = () => {};
const NOOP_DIAG = () => undefined;
const renderProviderActivityBlock = (block) => <ProviderActivity activity={block.activity} />;
const renderThinkingBlockItem = (block) => <ThinkingBlock block={block} />;
const MemoChatMessageList = memo(ChatMessageList);

/**
 * 同一弹窗和消息渲染器；云端与执行端只在请求与数据 adapter 上分流。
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
  onOpenConversation,
}) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [data, setData] = useState(null);
  // 轮次分页（flops）：累积已加载的原始消息（最旧在前），配 oldestRound/hasMore 向前翻。
  const [rawAccum, setRawAccum] = useState([]);
  const [oldestRound, setOldestRound] = useState(null);
  const [hasMore, setHasMore] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [refreshSerial, setRefreshSerial] = useState(0);
  const [toolCardViewMode, setToolCardViewMode] = useState({});
  const setToolCardMode = useCallback((key, mode) => setToolCardViewMode(previous => ({ ...previous, [key]: mode })), []);
  // 滚动锚定：加载更早时先记录「距底距离」，prepend 后按新高度还原 scrollTop，视口不跳。
  const bodyRef = useRef(null);
  const pendingAnchorRef = useRef(null);

  const isExecutor = agentType === 'claude' || agentType === 'cursor' || agentType === 'codex' || agentType === 'agy';

  // flops 轮次拉取：beforeRoundIndex=null → 最近一轮（初始/刷新）；否则取该下标之前一轮（加载更早）。
  const fetchFlopsRound = useCallback(
    async (beforeRoundIndex) => {
      const baseHeaders = withClientInstanceHeader({
        ...(typeof getAuthHeaders === 'function' ? getAuthHeaders() : {}),
        'Content-Type': 'application/json',
      });
      const body = { target: targetSessionId, agent_type: agentType, limit_rounds: 1 };
      if (beforeRoundIndex != null) body.before_round_index = beforeRoundIndex;
      if (typeof makeKConvWire === 'function') {
        try {
          const wire = await makeKConvWire(parentConversationId);
          if (wire) body.k_conv_wire = wire;
        } catch (e) {
          // 明文子对话不带 wire 也能读；加密的会回 needs_authorization。
          console.warn('[subagent_view] make k_conv_wire failed:', e?.message || e);
        }
      }
      const res = await fetch(
        `${API_BASE}/conversations/${encodeURIComponent(parentConversationId)}/subagent_view`,
        { method: 'POST', headers: baseHeaders, body: JSON.stringify(body) },
      );
      let json = null;
      try {
        json = await res.json();
      } catch {
        json = null;
      }
      if (!res.ok) {
        const detail = (json && (json.error || json.detail)) || '';
        const failure = new Error(detail || `加载子对话失败 (${res.status})`);
        failure.status = res.status;
        throw failure;
      }
      if (!json || json.success === false) {
        throw new Error((json && json.error) || '加载子对话失败');
      }
      return json;
    },
    [parentConversationId, targetSessionId, agentType, getAuthHeaders, makeKConvWire],
  );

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

      // flops：轮次分页——初始/刷新拉最近一轮，重置累积。
      const json = await fetchFlopsRound(null);
      setData(json);
      setRefreshSerial(value => value + 1);
      setRawAccum(
        Array.isArray(json.messages_full)
          ? json.messages_full
          : Array.isArray(json.messages)
            ? json.messages
            : [],
      );
      setOldestRound(typeof json.round_start_index === 'number' ? json.round_start_index : null);
      setHasMore(Boolean(json.has_more));
    } catch (e) {
      setError(e?.message || String(e));
      setData(null);
      setRawAccum([]);
      setHasMore(false);
    } finally {
      setLoading(false);
    }
  }, [parentConversationId, targetSessionId, isExecutor, agentType, deviceId, cwd, getAuthHeaders, fetchFlopsRound]);

  // 加载更早一轮：取 oldestRound 之前一轮，PREPEND 到累积消息头部（保持最旧在前）。
  const loadMore = useCallback(async () => {
    if (loadingMore || oldestRound == null || oldestRound <= 0) return;
    setLoadingMore(true);
    try {
      const json = await fetchFlopsRound(oldestRound);
      if (json.status === 'needs_authorization') {
        setData(json); setRawAccum([]); setHasMore(false);
        return;
      }
      const older = Array.isArray(json.messages_full)
        ? json.messages_full
        : Array.isArray(json.messages)
          ? json.messages
          : [];
      if (older.length) {
        // prepend 前记录距底距离；useLayoutEffect 在新内容布局后据此还原 scrollTop。
        const el = bodyRef.current;
        pendingAnchorRef.current = el ? el.scrollHeight - el.scrollTop : null;
        setRawAccum((prev) => [...older, ...prev]);
      }
      setOldestRound(typeof json.round_start_index === 'number' ? json.round_start_index : 0);
      setHasMore(Boolean(json.has_more));
    } catch (e) {
      // 加载更早失败不清空已显示内容，仅提示。
      setError(e?.message || String(e));
      if ([401, 403, 404].includes(e?.status)) { setData(null); setRawAccum([]); }
    } finally {
      setLoadingMore(false);
      setToolCardViewMode({});
    }
  }, [loadingMore, oldestRound, fetchFlopsRound]);

  useEffect(() => {
    if (!open) {
      setData(null);
      setError('');
      setLoading(false);
      setRawAccum([]);
      setOldestRound(null);
      setHasMore(false);
      setLoadingMore(false);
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

  useEffect(() => {
    if (!open || agentType !== 'grok' || !data?.is_running || data?.status === 'needs_authorization') return undefined;
    let cancelled = false;
    let timer;
    const refresh = async () => {
      try {
        const next = await fetchFlopsRound(null);
        if (cancelled) return;
        setData(next);
        if (next.status === 'needs_authorization') { setRawAccum([]); return; }
        const fresh = next.messages_full || next.messages || [];
        setRawAccum(previous => {
          const firstRun = fresh.find(message => message.role === 'user')?.run_id;
          const start = firstRun ? previous.findIndex(message => message.role === 'user' && message.run_id === firstRun) : -1;
          return start >= 0 ? [...previous.slice(0, start), ...fresh] : fresh;
        });
        setError('');
        if (next.is_running) timer = setTimeout(refresh, 2000);
      } catch (e) {
        if (!cancelled) {
          setError(e?.message || '刷新研究失败，请手动重试。');
          if ([401, 403, 404].includes(e?.status)) { setData(null); setRawAccum([]); }
        }
      }
    };
    timer = setTimeout(refresh, 2000);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [open, agentType, data?.is_running, data?.status, fetchFlopsRound, refreshSerial]);

  // 加载更早内容布局完成后还原滚动位置：新 scrollTop = 新 scrollHeight − 记录的距底距离，视口不跳。
  useLayoutEffect(() => {
    const el = bodyRef.current;
    if (el && pendingAnchorRef.current != null) {
      el.scrollTop = el.scrollHeight - pendingAnchorRef.current;
      pendingAnchorRef.current = null;
    }
  }, [rawAccum]);

  const locked = data && data.status === 'needs_authorization';
  const messages = useMemo(() => adaptSubagentView({ agentType, data, rawMessages: rawAccum }), [agentType, data, rawAccum]);

  if (!open) return null;

  const agentLabel =
    agentType === 'claude' ? 'Claude' : agentType === 'cursor' ? 'Cursor' : agentType === 'codex' ? 'Codex' : agentType === 'agy' ? 'Antigravity CLI' : agentType === 'grok' ? 'Grok X 研究' : 'Flops';
  const running = isExecutor ? Boolean(data && data.running) : Boolean(data && data.is_running);
  const emptyWorkMessage = {
    acp_disconnected_empty: 'ACP 连接已断开，未收到可展示的工作内容。',
    running_no_events_yet: `${agentLabel} 正在运行，尚未收到可展示的工作事件。`,
    provider_no_work_events: '本次会话未记录可展示的思考、工具调用或正文（上游未提供）。',
    empty_history: '本次会话暂无可展示的历史工作内容。',
  }[String(data?.empty_reason || '').trim()] || (running ? `${agentLabel} 正在运行，尚未收到可展示的工作内容。` : '暂无消息。');
  const sidShort = String(targetSessionId || '').slice(0, 8);
  const subtitleParts = [];
  if (sidShort) subtitleParts.push(`会话 ${sidShort}`);
  const executionLabels = { done: '已完成', incomplete: '阶段性结果', failed: '失败', stopped: '已停止本地执行', interrupted: '中断' };
  if (data && !locked) subtitleParts.push(running ? '运行中' : agentType === 'grok' ? (executionLabels[data.execution_status] || '执行状态未确认') : '已完成');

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
            {agentType === 'flops' && targetSessionId && typeof onOpenConversation === 'function' ? (
              // 「打开原对话」（仅 flops）：新标签页打开该子对话。
              <button
                type="button"
                className="subagent-view-refresh"
                onClick={() => onOpenConversation(targetSessionId)}
                title="打开原对话"
                aria-label="打开原对话"
              >
                <ExternalLink size={14} aria-hidden="true" />
              </button>
            ) : null}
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

        <div className="subagent-view-modal-body" ref={bodyRef}>
          {error ? <div className="subagent-view-state subagent-view-state--error" role="alert">{error}</div> : null}
          {loading && !data ? (
            // 初始加载：骨架屏占位（保持正常高度、不塌陷），数据到了再替换成真实内容。
            <div className="subagent-view-skeleton" aria-hidden="true">
              {[0, 1].map((t) => (
                <div className="subagent-view-skel-turn" key={t}>
                  <div className="subagent-view-skel-bar subagent-view-skel-user" />
                  <div className="subagent-view-skel-lines">
                    <div className="subagent-view-skel-bar w30" />
                    <div className="subagent-view-skel-bar w95" />
                    <div className="subagent-view-skel-bar w85" />
                    <div className="subagent-view-skel-bar w70" />
                    <div className="subagent-view-skel-card" />
                  </div>
                </div>
              ))}
            </div>
          ) : locked ? (
            <div className="subagent-view-locked">
              该加密子对话需在对话中授权后才能查看。
            </div>
          ) : messages.length ? (
            <ConversationIdContext.Provider value={targetSessionId || ''}>
              <ToolCardDiagContext.Provider value={NOOP_DIAG}>
                <div className="cursor-agent-card cursor-agent-card-body">
                {hasMore ? (
                  // 更早的轮次在上方：顶部「加载更早」按钮向前翻一轮。
                  <div className="subagent-view-loadmore">
                    <button
                      type="button"
                      className="subagent-view-loadmore-btn"
                      onClick={loadMore}
                      disabled={loadingMore}
                    >
                      {loadingMore ? '加载中…' : '加载更早对话'}
                    </button>
                  </div>
                ) : null}
                <MemoChatMessageList
                  messages={messages}
                  assistantLabel={agentLabel}
                  renderProviderActivity={renderProviderActivityBlock}
                  renderThinkingBlock={renderThinkingBlockItem}
                  conversationId={targetSessionId}
                  toolCardViewMode={toolCardViewMode}
                  setToolCardMode={setToolCardMode}
                  stickyExpandVisibleByKey={EMPTY_OBJECT}
                  fileCardScrollRefs={EMPTY_OBJECT}
                  onSafetyDecision={NOOP}
                  submittingSafetyReviewId={null}
                  onAuthorizationDecision={NOOP}
                  submittingAuthorizationId={null}
                  hideEmptyPlaceholder
                />
                {isExecutor && data && (!Array.isArray(data.agent_blocks) || data.agent_blocks.length === 0) && (data.empty_reason || running) ? (
                  <div className="subagent-view-state">{emptyWorkMessage}</div>
                ) : null}
                </div>
              </ToolCardDiagContext.Provider>
            </ConversationIdContext.Provider>
          ) : !error ? (
            <div className="subagent-view-state">{emptyWorkMessage}</div>
          ) : null}
        </div>
      </div>
    </div>
  );

  return createPortal(body, document.body);
}

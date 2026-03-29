import { useState, useEffect, useLayoutEffect, useRef, useMemo, useCallback, Fragment } from 'react';
import {
  formatUsageTiny,
  formatConversationUsageHeaderLine,
  formatUsageHoverDetail,
  getConversationContextCompressMessagePercent,
} from '../utils/formatUsage.js';
import { flushSync } from 'react-dom';
import { useParams, useNavigate } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import {
  mergeDocumentBlocks,
  formatMessageTime,
  MarkdownContent,
  ToolBlockRenderer,
  UsageHoverTooltip,
  USAGE_HINT_INLINE_ELLIPSIS_CLASS,
  ContextCompressDivider,
  resolveContextCompressDividerPlacement,
} from '../flops-chat-ui';
import '../flops-chat-ui/chat-ui.css';
import {
  rawMessagesToLocal,
  mapRawMessageIndexToLocalAssistantIndex,
  resolveLocalAssistantIndexFromRawUsageIndex,
  rawCoversExclusiveEndToVisualPlacement,
} from '../utils/messageTransform.js';
import { mergeToolResultChunk } from '../flops-chat-ui/utils/toolResultPatch.js';
import { useComposerStackedLayout } from '../utils/useComposerStackedLayout.js';
import ConversationList from '../components/ConversationList';
import ConversationInfoModal from '../components/ConversationInfoModal';
import AccountMenu from '../components/AccountMenu';
import ModelPicker from '../components/ModelPicker';
import AgentPicker from '../components/AgentPicker';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import { ADMIN_USER_IDS } from '../constants.js';
import './Chat.css';

const API_BASE = '/api';
const CHAT_V2_RECONNECT_MAX = 8;
const CHAT_V2_RECONNECT_DELAY_MS = 300;

const TOOL_PACKAGE_NAV_NAMES = ['open_tool_packages', 'close_tool_packages'];

function isToolPackageNav(name) {
  return TOOL_PACKAGE_NAV_NAMES.includes(name);
}

function formatAgentDisplayLabel(agentId) {
  const s = String(agentId || '').trim();
  if (!s || s === 'default') return 'FLOPS';
  return s;
}

function getToolPackageNavLabel(name, args) {
  let paths = [];
  try {
    const raw = typeof args === 'string' ? args : (args && typeof args === 'object' ? JSON.stringify(args) : '{}');
    const obj = typeof raw === 'string' ? JSON.parse(raw || '{}') : raw;
    paths = Array.isArray(obj.package_paths) ? obj.package_paths : [];
  } catch (_) {}
  const list = paths.map((p) => (typeof p === 'string' ? p : String(p))).filter(Boolean);
  const isOpen = name === 'open_tool_packages';
  if (list.length === 0) return isOpen ? '工具包已激活' : '工具包已关闭';
  if (list.length === 1) return `${list[0]} 工具包已${isOpen ? '激活' : '关闭'}`;
  return `${list[0]} 等 ${list.length} 个工具包已${isOpen ? '激活' : '关闭'}`;
}

/** v2 刷新恢复：去掉「最后一条 user 之后」的未完成回复，避免与 buffer 回放重复展示 */
function truncateMessagesAfterLastUser(messages) {
  let lastUserIdx = -1;
  for (let i = 0; i < messages.length; i++) {
    if (messages[i].role === 'user') lastUserIdx = i;
  }
  if (lastUserIdx < 0) return messages;
  return messages.slice(0, lastUserIdx + 1);
}

/** messagesEndRef 的父节点即 `.chat-messages` 滚动容器 */
function scrollThreadIfNearBottom(messagesEndRef, behavior) {
  const list = messagesEndRef.current?.parentElement;
  if (!list) return;
  const threshold = 100;
  const isNearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < threshold;
  if (isNearBottom) list.scrollTo({ top: list.scrollHeight, behavior });
}

/** 将 `[data-flops-context-compress-anchor]` 滚到对话区垂直方向大致居中 */
function scrollChatToContextCompressCentered(messagesEndRef) {
  const container = messagesEndRef.current?.parentElement;
  if (!container) return;
  const anchor = container.querySelector("[data-flops-context-compress-anchor]");
  if (!anchor) return;
  const cr = container.getBoundingClientRect();
  const er = anchor.getBoundingClientRect();
  const anchorTopInContent = container.scrollTop + (er.top - cr.top);
  const target = anchorTopInContent - container.clientHeight / 2 + er.height / 2;
  const maxScroll = Math.max(0, container.scrollHeight - container.clientHeight);
  container.scrollTo({ top: Math.min(maxScroll, Math.max(0, target)), behavior: "smooth" });
}

export default function Chat({ routeConversationId }) {
  const params = useParams();
  /** 与 App 中 pathless layout 配合：Chat 挂在父级时 useParams 拿不到 c/:id，需由父传入 */
  const conversationId =
    routeConversationId !== undefined ? routeConversationId : params.conversationId;
  const navigate = useNavigate();
  const { user, token, getAuthHeaders, logout } = useAuthContext();
  const { showTokenUsageInChat, usageCurrencyDisplay } = useDisplaySettings();
  /** 始终为当前路由对话 id，供流式回调判断「是否仍应对该会话更新 UI」 */
  const conversationIdRef = useRef(conversationId);
  conversationIdRef.current = conversationId;
  /** 用户主动发送/重答 的 chat_v2 fetch：切换对话时中止，避免旧流污染新会话 state */
  const outboundStreamAbortRef = useRef(null);
  /** 刷新后恢复 chat_v2 订阅流的 AbortController，供「停止」与切会话共用 */
  const resumeStreamAbortRef = useRef(null);
  /** 用户点击「停止」：与路由切换中止区分，避免错误提示或错误收尾 */
  const manualStopRef = useRef(false);
  /** 首页「发首条消息新建对话」 navigate 后，下一帧不要 setStreaming(false)，否则刚拉起的 outbound 流会被抹掉 */
  const skipOutboundStreamResetOnRouteRef = useRef(false);
  /**
   * POST 创建会话后立即 navigate 到 /c/:id 时，若立刻 GET /conversations/:id，会与同进程的 chat_v2 SSE 争用事件循环而长时间挂起，
   * UI 会卡在「加载对话…」全屏遮罩。此时会话与首条 user 消息已在 sendMessage 里写入 state，应跳过阻塞式 GET，直到 outbound 流结束再靠 done 回调拉取。
   * 值为 conversation_id 字符串时表示对该 id 跳过 loadConversation。
   */
  const deferConversationGetUntilStreamDoneRef = useRef(null);
  const [conversation, setConversation] = useState(null);
  const [messages, setMessages] = useState([]); // 本地格式：role, content, blocks?, metadata?
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  /** 切换侧边栏会话时拉取 GET /conversations/:id 的过渡态，避免先高亮侧栏仍显示上一会话内容 */
  const [conversationFetchLoading, setConversationFetchLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  /** 当前流式是否来自「恢复未完成 chat_v2」（刷新/重连 subscribe_only），用于占位与角标 copy */
  const [streamingFromResume, setStreamingFromResume] = useState(false);
  const [currentAssistantBlocks, setCurrentAssistantBlocks] = useState([]);
  const [thinkingStatus, setThinkingStatus] = useState('');
  const [toolCardViewMode, setToolCardViewMode] = useState({});
  /** 目录价与当前选用模型，供用量悬停与底部模型切换 */
  const [modelConfigSnapshot, setModelConfigSnapshot] = useState({
    model_price_reference: {},
    selected_model: null,
    selected_model_label: null,
    available_models: {},
  });
  const [modelMenuOpen, setModelMenuOpen] = useState(false);
  const modelMenuRef = useRef(null);
  const [agentIds, setAgentIds] = useState([]);
  /** 对话信息弹窗：null 关闭；有值时展示该摘要并联拉记忆 */
  const [conversationInfoSummary, setConversationInfoSummary] = useState(null);
  const [draftAgentId, setDraftAgentId] = useState(null);
  const [draftAgentProfile, setDraftAgentProfile] = useState({ display_name: '', call_name: '' });
  const [agentMenuOpen, setAgentMenuOpen] = useState(false);
  const agentMenuRef = useRef(null);
  const messagesEndRef = useRef(null);
  const attachmentInputRef = useRef(null);
  const composerTextareaRef = useRef(null);
  const composerStacked = useComposerStackedLayout(input, composerTextareaRef);
  /** 待发送附件（与 FlopsDesktop 一致，发送时经 /api/file_to_url 上传后并入 message） */
  const [pendingAttachments, setPendingAttachments] = useState([]);

  const setToolCardMode = useCallback((k, m) => {
    setToolCardViewMode((prev) => {
      if (prev[k] === m) return prev;
      return { ...prev, [k]: m };
    });
  }, []);

  useEffect(() => {
    if (!token) {
      navigate('/login');
      return;
    }

    const ac = new AbortController();
    const rid = conversationId;

    const loadConversation = async () => {
      if (!rid) {
        setConversationFetchLoading(false);
        setConversation(null);
        setMessages([]);
        return;
      }
      // 首条消息创建会话后的路由切换：保留本地乐观状态，不阻塞在 GET（见 deferConversationGetUntilStreamDoneRef 注释）
      if (deferConversationGetUntilStreamDoneRef.current === rid) {
        setConversationFetchLoading(false);
        return;
      }
      setConversationFetchLoading(true);
      setConversation(null);
      setMessages([]);
      try {
        const response = await fetch(`${API_BASE}/conversations/${rid}`, {
          headers: getAuthHeaders(),
          signal: ac.signal,
        });
        if (!response.ok) throw new Error('对话不存在');
        const data = await response.json();
        if (conversationIdRef.current !== rid) return;
        setConversation(data);
        let localMsgs = rawMessagesToLocal(data.messages || []);
        if (data.active_chat_v2_run_id) {
          localMsgs = truncateMessagesAfterLastUser(localMsgs);
        }
        setMessages(localMsgs);
      } catch (error) {
        if (error?.name === 'AbortError') return;
        console.error('加载对话失败:', error);
        if (conversationIdRef.current === rid) {
          setConversationFetchLoading(false);
        }
        navigate('/');
      } finally {
        if (conversationIdRef.current === rid) {
          setConversationFetchLoading(false);
        }
      }
    };

    loadConversation();
    return () => {
      ac.abort();
    };
  }, [conversationId, token, navigate, getAuthHeaders]);

  /** 切换走别的会话或回首页时，勿让「跳过 GET」标记泄漏到后续进入 /c/:id */
  useEffect(() => {
    const d = deferConversationGetUntilStreamDoneRef.current;
    if (!d) return;
    if (conversationId !== d) {
      deferConversationGetUntilStreamDoneRef.current = null;
    }
  }, [conversationId]);

  /** 首页新会话草稿：拉取可选逻辑 agent 列表 */
  useEffect(() => {
    if (!token || conversationId) return;
    const ac = new AbortController();
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/agentf/agent-ids`, {
          headers: getAuthHeaders(),
          signal: ac.signal,
        });
        if (!res.ok) return;
        const data = await res.json();
        const ids = Array.isArray(data.agent_ids) ? data.agent_ids.map(String) : [];
        setAgentIds(ids);
      } catch (e) {
        if (e?.name !== 'AbortError') {
          /* 可选：列表失败时仍可发首条消息，由服务端解析默认 agent */
        }
      }
    })();
    return () => ac.abort();
  }, [token, conversationId, getAuthHeaders]);

  /** 草稿页默认选中字母序第一个 agent（与 resolve_conversation_bound_agent_id 一致） */
  useEffect(() => {
    if (conversationId) return;
    if (!agentIds.length) return;
    setDraftAgentId((prev) => (prev && agentIds.includes(prev) ? prev : agentIds[0]));
  }, [conversationId, agentIds]);

  /** 首页草稿：拉取当前选中 agent 的显示名等（用于气泡标签） */
  useEffect(() => {
    if (!token || conversationId || !draftAgentId) return;
    const ac = new AbortController();
    (async () => {
      try {
        const res = await fetch(
          `${API_BASE}/agent/profile?agent_id=${encodeURIComponent(draftAgentId)}`,
          { headers: getAuthHeaders(), signal: ac.signal },
        );
        if (!res.ok) {
          setDraftAgentProfile({ display_name: '', call_name: '' });
          return;
        }
        const data = await res.json();
        setDraftAgentProfile({
          display_name: typeof data.display_name === 'string' ? data.display_name : '',
          call_name: typeof data.call_name === 'string' ? data.call_name : '',
        });
      } catch (e) {
        if (e?.name !== 'AbortError') {
          setDraftAgentProfile({ display_name: '', call_name: '' });
        }
      }
    })();
    return () => ac.abort();
  }, [token, conversationId, draftAgentId, getAuthHeaders]);

  useEffect(() => {
    if (!token) return;
    const ac = new AbortController();
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/models/config`, {
          headers: getAuthHeaders(),
          signal: ac.signal,
        });
        if (!res.ok) return;
        const data = await res.json();
        const ref =
          data?.model_price_reference && typeof data.model_price_reference === 'object'
            ? data.model_price_reference
            : {};
        const sel = typeof data?.selected_model === 'string' ? data.selected_model : null;
        const label =
          typeof data?.selected_model_label === 'string' ? data.selected_model_label : sel;
        const am =
          data?.available_models && typeof data.available_models === 'object' && !Array.isArray(data.available_models)
            ? data.available_models
            : {};
        setModelConfigSnapshot({
          model_price_reference: ref,
          selected_model: sel,
          selected_model_label: label,
          available_models: am,
        });
      } catch (e) {
        if (e?.name !== 'AbortError') {
          /* 目录价可选 */
        }
      }
    })();
    return () => ac.abort();
  }, [token, getAuthHeaders]);

  const modelOptions = useMemo(() => {
    const am = modelConfigSnapshot.available_models || {};
    const entries = Object.entries(am);
    if (entries.length > 0) {
      return entries
        .filter(([, v]) => typeof v === 'string' && v.trim())
        .map(([label, modelId]) => ({ label: label || modelId, value: modelId.trim() }))
        .sort((a, b) => a.label.localeCompare(b.label, 'zh-CN'));
    }
    const sel = modelConfigSnapshot.selected_model;
    if (typeof sel === 'string' && sel.trim()) {
      return [
        {
          label: modelConfigSnapshot.selected_model_label || sel.trim(),
          value: sel.trim(),
        },
      ];
    }
    return [];
  }, [modelConfigSnapshot]);

  const selectedModelLabel = useMemo(() => {
    const sel = modelConfigSnapshot.selected_model;
    if (!sel) return '模型';
    const found = modelOptions.find((o) => o.value === sel);
    if (found) return found.label;
    return modelConfigSnapshot.selected_model_label || sel;
  }, [modelConfigSnapshot, modelOptions]);

  const handleSelectModel = useCallback(
    async (modelId) => {
      const model = String(modelId || '').trim();
      if (!model) return;
      setModelMenuOpen(false);
      if (model === modelConfigSnapshot.selected_model) return;
      const snapshotBefore = modelConfigSnapshot;
      const opt = modelOptions.find((o) => o.value === model);
      setModelConfigSnapshot((s) => ({
        ...s,
        selected_model: model,
        selected_model_label: opt?.label ?? s.selected_model_label,
      }));
      try {
        const res = await fetch(`${API_BASE}/models/select`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ model }),
        });
        if (!res.ok) {
          const errText = await res.text().catch(() => '');
          throw new Error(errText || `HTTP ${res.status}`);
        }
        const data = await res.json();
        setModelConfigSnapshot((s) => {
          const ref =
            data?.model_price_reference && typeof data.model_price_reference === 'object'
              ? data.model_price_reference
              : s.model_price_reference;
          const sel = typeof data?.selected_model === 'string' ? data.selected_model : model;
          const label =
            typeof data?.selected_model_label === 'string'
              ? data.selected_model_label
              : opt?.label ?? sel;
          const am =
            data?.available_models && typeof data.available_models === 'object' && !Array.isArray(data.available_models)
              ? data.available_models
              : s.available_models;
          return {
            model_price_reference: ref,
            selected_model: sel,
            selected_model_label: label,
            available_models: am,
          };
        });
      } catch (e) {
        console.error(e);
        setModelConfigSnapshot(snapshotBefore);
      }
    },
    [modelConfigSnapshot, modelOptions, getAuthHeaders],
  );

  const agentPickerOptions = useMemo(
    () => agentIds.map((id) => ({ value: id, label: formatAgentDisplayLabel(id) })),
    [agentIds],
  );

  const openConversationInfoFromHeader = useCallback(() => {
    if (!conversationId || conversationFetchLoading || !conversation) return;
    setConversationInfoSummary({
      id: conversation.id || conversationId,
      title: conversation.title,
      created_at: conversation.created_at,
      updated_at: conversation.updated_at,
      message_count: Array.isArray(conversation.messages) ? conversation.messages.length : undefined,
      bound_agent_id: conversation.bound_agent_id,
      agent_profile: conversation.agent_profile,
      memory_impressions: conversation.memory_impressions,
    });
  }, [conversationId, conversationFetchLoading, conversation]);

  const composerAgentLabel = useMemo(() => {
    const fromProf = (conversation?.agent_profile?.display_name || '').trim();
    if (fromProf) return fromProf;
    if (conversationId) {
      const bound = String(conversation?.bound_agent_id || '').trim();
      return formatAgentDisplayLabel(bound || 'default');
    }
    const draftDn = (draftAgentProfile.display_name || '').trim();
    if (draftDn) return draftDn;
    return formatAgentDisplayLabel(draftAgentId);
  }, [
    conversationId,
    conversation?.bound_agent_id,
    conversation?.agent_profile?.display_name,
    draftAgentId,
    draftAgentProfile.display_name,
  ]);

  /** 每条助手气泡与流式占位左侧标题（与 composer 区 agent 标签一致） */
  const assistantBubbleName = composerAgentLabel;

  const handleSelectAgent = useCallback((agentId) => {
    const id = String(agentId || '').trim();
    if (!id) return;
    setDraftAgentId(id);
    setAgentMenuOpen(false);
  }, []);

  useEffect(() => {
    if (!modelMenuOpen && !agentMenuOpen) return;
    function handleDocumentPointerDown(event) {
      if (modelMenuOpen && modelMenuRef.current && !modelMenuRef.current.contains(event.target)) {
        setModelMenuOpen(false);
      }
      if (agentMenuOpen && agentMenuRef.current && !agentMenuRef.current.contains(event.target)) {
        setAgentMenuOpen(false);
      }
    }
    document.addEventListener('mousedown', handleDocumentPointerDown);
    return () => document.removeEventListener('mousedown', handleDocumentPointerDown);
  }, [modelMenuOpen, agentMenuOpen]);

  /** 切换路由会话时清掉「上一会话」的流式块与思考条，避免 sayMessage 的 assistant 块挂到新会话上（finally 在换页时可能故意不清 streaming 以免竞态） */
  useEffect(() => {
    setCurrentAssistantBlocks([]);
    setThinkingStatus('');
    setStreamingFromResume(false);
    setAgentMenuOpen(false);
    if (skipOutboundStreamResetOnRouteRef.current) {
      skipOutboundStreamResetOnRouteRef.current = false;
    } else {
      setStreaming(false);
    }
  }, [conversationId]);

  useEffect(() => {
    return () => {
      // 与 skipOutboundStreamResetOnRouteRef 一致：首页首条消息 navigate 到 /c/:id 时勿中止刚发起的 outbound 流
      if (skipOutboundStreamResetOnRouteRef.current) return;
      outboundStreamAbortRef.current?.abort();
      outboundStreamAbortRef.current = null;
    };
  }, [conversationId]);

  /** 页面刷新或重新打开：服务端仍标记有进行中的 chat_v2 run 时，自动订阅并回放 + 续播 */
  useEffect(() => {
    const rid = conversation?.active_chat_v2_run_id;
    if (!token || !conversationId || !rid) return;

    const effectConvId = conversationId;
    const ac = new AbortController();
    resumeStreamAbortRef.current = ac;
    let cancelled = false;
    const isRestoreActive = () => conversationIdRef.current === effectConvId && !cancelled;

    (async () => {
      setStreaming(true);
      setStreamingFromResume(true);
      setCurrentAssistantBlocks([]);
      setThinkingStatus('');

      let v2RunId = rid;
      let replayFrom = 0;
      let reconnectAttempt = 0;
      let streamCompleted = false;
      let assistantMessageContent = '';
      let isNewStep = false;
      let localAssistantBlocks = [];

      const syncBlocks = () => {
        if (!isRestoreActive()) return;
        setCurrentAssistantBlocks([...localAssistantBlocks]);
      };

      const appendTextChunk = (chunk) => {
        if (!chunk) return;
        const last = localAssistantBlocks[localAssistantBlocks.length - 1];
        if (last && last.type === 'text') {
          last.content += chunk;
        } else {
          localAssistantBlocks = [...localAssistantBlocks, { type: 'text', content: chunk }];
        }
        syncBlocks();
      };

      const findLastToolByIndex = (index) => {
        for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
          if (localAssistantBlocks[i].type === 'tool' && localAssistantBlocks[i].index === index) return i;
        }
        return -1;
      };

      const upsertToolByIndex = (idx, name, patch) => {
        const i = findLastToolByIndex(idx);
        const existing = i >= 0 && localAssistantBlocks[i].status === 'completed';
        if (i >= 0 && !existing) {
          localAssistantBlocks[i] = { ...localAssistantBlocks[i], ...patch };
        } else {
          localAssistantBlocks = [
            ...localAssistantBlocks,
            {
              type: 'tool',
              index: idx,
              tool_name: name || '',
              status: 'pending',
              arguments: '',
              result: null,
              ...patch,
            },
          ];
        }
        syncBlocks();
      };

      const consumeReader = async (reader) => {
        const decoder = new TextDecoder('utf-8');
        let buffer = '';
        while (isRestoreActive()) {
          const { done, value } = await reader.read();
          if (done) break;
          if (!value) continue;
          buffer += decoder.decode(value, { stream: true });
          let newlineIndex;
          while ((newlineIndex = buffer.indexOf('\n')) !== -1) {
            const line = buffer.slice(0, newlineIndex);
            buffer = buffer.slice(newlineIndex + 1);
            if (line.trim() === '') continue;
            if (!line.startsWith('data: ')) continue;
            try {
              const jsonStr = line.slice(6).trim();
              if (!jsonStr) continue;
              replayFrom += 1;
              const data = JSON.parse(jsonStr);
              if (data.type === 'v2_run') {
                if (typeof data.run_id === 'string' && data.run_id) v2RunId = data.run_id;
                continue;
              }
              if (data.error) throw new Error(data.error);

              if (data.type === 'thinking') {
                if (isRestoreActive()) flushSync(() => setThinkingStatus('thinking'));
              } else if (data.type === 'checking_tools') {
                if (isRestoreActive()) flushSync(() => setThinkingStatus('checking_tools'));
              } else if (data.type === 'tool_call_start') {
                const idx = data.index ?? 0;
                flushSync(() => {
                  upsertToolByIndex(idx, data.name, {
                    tool_name: data.name || '',
                    status: 'pending',
                    arguments: '',
                    streaming_content: '',
                  });
                });
              } else if (data.type === 'tool_call_delta') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = {
                    ...localAssistantBlocks[i],
                    arguments: (localAssistantBlocks[i].arguments || '') + (data.arguments_delta || ''),
                  };
                  syncBlocks();
                }
              } else if (data.type === 'tool_call_ready') {
                const idx = data.index ?? 0;
                upsertToolByIndex(idx, data.name, {
                  tool_name: data.name || '',
                  arguments: data.arguments ?? '{}',
                  status: 'waiting',
                });
              } else if (data.type === 'tool_call_executing') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'running' };
                  if (isRestoreActive()) setThinkingStatus('tool_running');
                  syncBlocks();
                }
              } else if (data.type === 'tool_call_done') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed' };
                  if (isRestoreActive()) setThinkingStatus('tool_result');
                  syncBlocks();
                }
              } else if (data.type === 'tool_start') {
                if (isRestoreActive()) setThinkingStatus('tool_running');
                const idx = data.index;
                const toolName = data.tool_name || '';
                const toolArgs = data.arguments ?? '{}';
                if (typeof idx === 'number') {
                  upsertToolByIndex(idx, toolName, {
                    status: 'running',
                    arguments: toolArgs,
                    streaming_content: '',
                  });
                } else {
                  localAssistantBlocks = [
                    ...localAssistantBlocks,
                    {
                      type: 'tool',
                      tool_name: toolName,
                      status: 'running',
                      arguments: toolArgs,
                      result: null,
                      streaming_content: '',
                    },
                  ];
                  syncBlocks();
                }
              } else if (data.type === 'tool_stream') {
                const chunk = typeof data.chunk === 'string' ? data.chunk : '';
                if (chunk) {
                  const toolName = data.tool_name || 'local_cursor_agent';
                  for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                    const b = localAssistantBlocks[i];
                    if (b.type === 'tool' && (b.tool_name === toolName || b.name === toolName) && b.status === 'running') {
                      localAssistantBlocks[i] = {
                        ...b,
                        streaming_content: (b.streaming_content || '') + chunk,
                      };
                      break;
                    }
                  }
                  syncBlocks();
                }
              } else if (data.type === 'tool_result_chunk') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  const cur = localAssistantBlocks[i];
                  const result = mergeToolResultChunk(cur.result, data);
                  localAssistantBlocks[i] = { ...cur, result };
                  syncBlocks();
                }
              } else if (data.type === 'tool_result') {
                const idx = data.index;
                if (typeof idx === 'number') {
                  const i = findLastToolByIndex(idx);
                  if (i >= 0) {
                    localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed', result: data.result };
                  }
                } else {
                  for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                    const b = localAssistantBlocks[i];
                    if (b.type === 'tool' && (b.tool_name === data.tool_name || b.name === data.tool_name) && b.status === 'running') {
                      localAssistantBlocks[i] = { ...b, status: 'completed', result: data.result };
                      break;
                    }
                  }
                }
                if (isRestoreActive()) setThinkingStatus('tool_result');
                syncBlocks();
              } else if (data.type === 'step_complete') {
                if (isRestoreActive()) flushSync(() => setThinkingStatus('thinking'));
                isNewStep = true;
              } else if (data.content) {
                if (isRestoreActive()) flushSync(() => setThinkingStatus(''));
                if (isNewStep) {
                  assistantMessageContent = '';
                  isNewStep = false;
                }
                assistantMessageContent += data.content;
                appendTextChunk(data.content);
              } else if (data.type === 'usage') {
                if (
                  data.usage_stats &&
                  conversationIdRef.current === effectConvId &&
                  data.conversation_id === effectConvId
                ) {
                  setConversation((prev) => {
                    const next = { ...(prev || {}), usage_stats: data.usage_stats };
                    if (data.usage_run) {
                      const ur = [...(prev?.usage_runs || [])];
                      const ix = ur.findIndex((r) => r.run_id === data.usage_run.run_id);
                      if (ix >= 0) ur[ix] = data.usage_run;
                      else ur.push(data.usage_run);
                      next.usage_runs = ur;
                    }
                    return next;
                  });
                }
              } else if (data.type === 'cancelled') {
                if (!isRestoreActive()) return;
                streamCompleted = true;
                setCurrentAssistantBlocks([]);
                setStreaming(false);
                setStreamingFromResume(false);
                setThinkingStatus('');
                setLoading(false);
                const reloadResponse = await fetch(`${API_BASE}/conversations/${effectConvId}`, {
                  headers: getAuthHeaders(),
                });
                if (reloadResponse.ok && conversationIdRef.current === effectConvId) {
                  const updatedConv = await reloadResponse.json();
                  setConversation(updatedConv);
                  setMessages(rawMessagesToLocal(updatedConv.messages || []));
                  window.dispatchEvent(new Event('conversation-updated'));
                }
                return;
              } else if (data.done) {
                if (!isRestoreActive()) return;
                streamCompleted = true;
                setCurrentAssistantBlocks([]);
                setStreaming(false);
                setStreamingFromResume(false);
                setThinkingStatus('');

                setMessages((prev) => [...prev, { role: 'assistant', content: assistantMessageContent, blocks: mergeDocumentBlocks(localAssistantBlocks) }]);

                const reloadResponse = await fetch(`${API_BASE}/conversations/${effectConvId}`, {
                  headers: getAuthHeaders(),
                });
                if (reloadResponse.ok) {
                  const updatedConv = await reloadResponse.json();
                  if (conversationIdRef.current === effectConvId) {
                    setConversation(updatedConv);
                    setMessages(rawMessagesToLocal(updatedConv.messages || []));
                    window.dispatchEvent(new Event('conversation-updated'));
                  }
                }
                return;
              }
            } catch (e) {
              console.error('解析 SSE 数据失败:', e, 'Line:', line);
            }
          }
          if (streamCompleted) return;
        }
        if (streamCompleted) return;
      };

      try {
        while (!streamCompleted && isRestoreActive()) {
          const isReconnect = reconnectAttempt > 0;
          const requestPayload = {
            subscribe_only: true,
            run_id: v2RunId,
            replay_from: isReconnect ? replayFrom : 0,
          };
          const response = await fetch(`${API_BASE}/conversations/${effectConvId}/chat_v2`, {
            method: 'POST',
            headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
            body: JSON.stringify(requestPayload),
            signal: ac.signal,
          });
          if (!response.ok) {
            if (response.status === 404) {
              const again = await fetch(`${API_BASE}/conversations/${effectConvId}`, { headers: getAuthHeaders() });
              if (again.ok && conversationIdRef.current === effectConvId) {
                const updatedConv = await again.json();
                setConversation(updatedConv);
                setMessages(rawMessagesToLocal(updatedConv.messages || []));
              }
            }
            if (!isReconnect) throw new Error(`恢复流失败(${response.status})`);
            throw new Error(`恢复流重连失败(${response.status})`);
          }
          if (!response.body) throw new Error('流响应缺少 body');
          await consumeReader(response.body.getReader());
          if (streamCompleted || !isRestoreActive()) break;
          if (!v2RunId) throw new Error('流缺少 run_id');
          reconnectAttempt += 1;
          if (reconnectAttempt > CHAT_V2_RECONNECT_MAX) {
            throw new Error('恢复流重连次数已达上限');
          }
          await new Promise((r) => setTimeout(r, CHAT_V2_RECONNECT_DELAY_MS));
        }
      } catch (err) {
        if (err?.name === 'AbortError' || cancelled) return;
        console.error('恢复 chat_v2 流失败:', err);
        if (conversationIdRef.current !== effectConvId) return;
        const again = await fetch(`${API_BASE}/conversations/${effectConvId}`, { headers: getAuthHeaders() });
        if (again.ok && conversationIdRef.current === effectConvId) {
          const updatedConv = await again.json();
          setConversation(updatedConv);
          setMessages(rawMessagesToLocal(updatedConv.messages || []));
        }
      } finally {
        if (!cancelled && conversationIdRef.current === effectConvId) {
          setStreaming(false);
          setStreamingFromResume(false);
          setCurrentAssistantBlocks([]);
          setThinkingStatus('');
        }
      }
    })();

    return () => {
      cancelled = true;
      resumeStreamAbortRef.current = null;
      ac.abort();
      setStreaming(false);
      setStreamingFromResume(false);
      setCurrentAssistantBlocks([]);
      setThinkingStatus('');
    };
  }, [conversationId, conversation?.active_chat_v2_run_id, token, getAuthHeaders]);

  /**
   * 切会话 / 拉完列表 / 流式结束：绘制前瞬贴底，避免闪动。
   * 流式进行中：在同一 layout 阶段用已提交的 DOM 做 near-bottom + smooth，避免块内抢跑导致 scrollHeight 过时。
   */
  useLayoutEffect(() => {
    const list = messagesEndRef.current?.parentElement;
    if (!list) return;
    // 恢复流刷新后 scrollTop 常为 0，near-bottom 不成立，需与加载完成一样瞬贴底。
    if (
      conversationFetchLoading ||
      !streaming ||
      streamingFromResume
    ) {
      list.scrollTop = list.scrollHeight;
      return;
    }
    scrollThreadIfNearBottom(messagesEndRef, 'smooth');
  }, [
    messages,
    currentAssistantBlocks,
    conversationFetchLoading,
    streaming,
    streamingFromResume,
  ]);

  const postCancelConversation = useCallback(
    async (cid) => {
      if (!cid) return;
      try {
        const res = await fetch(`${API_BASE}/conversations/${cid}/cancel`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({}),
        });
        if (!res.ok) await res.json().catch(() => ({}));
      } catch {
        /* ignore */
      }
    },
    [getAuthHeaders],
  );

  const handleStopCurrentRun = useCallback(async () => {
    if (!loading && !streaming) return;
    const cid = conversationIdRef.current;
    manualStopRef.current = true;

    const snapshotBlocks = [...currentAssistantBlocks];
    const snapshotText = snapshotBlocks
      .filter((b) => b.type === 'text')
      .map((b) => b.content)
      .join('');

    if (snapshotBlocks.length > 0 || (snapshotText && snapshotText.trim())) {
      const stoppedPrefix = '[已停止]\n';
      const text = (snapshotText || '').trim();
      flushSync(() => {
        setMessages((prev) => [
          ...prev,
          {
            role: 'assistant',
            content: text ? `${stoppedPrefix}${text}` : '[已停止]',
            blocks: [{ type: 'text', content: stoppedPrefix }, ...mergeDocumentBlocks(snapshotBlocks)],
          },
        ]);
      });
    }

    outboundStreamAbortRef.current?.abort();
    resumeStreamAbortRef.current?.abort();

    if (cid) {
      await postCancelConversation(cid);
    }

    setLoading(false);
    setStreaming(false);
    setStreamingFromResume(false);
    setCurrentAssistantBlocks([]);
    setThinkingStatus('');
    manualStopRef.current = false;
    window.dispatchEvent(new Event('conversation-updated'));
  }, [loading, streaming, currentAssistantBlocks, postCancelConversation]);

  const handlePickAttachments = useCallback(() => {
    attachmentInputRef.current?.click();
  }, []);

  const handleAttachmentSelected = useCallback((event) => {
    const files = Array.from(event.target.files || []);
    if (files.length) setPendingAttachments((prev) => [...prev, ...files]);
    event.target.value = '';
  }, []);

  const handleRemoveAttachment = useCallback((indexToRemove) => {
    setPendingAttachments((prev) => prev.filter((_, i) => i !== indexToRemove));
  }, []);

  /** @param {File[]} files */
  const uploadFilesForChat = useCallback(
    async (files) => {
      const auth = getAuthHeaders();
      const headers = {};
      if (auth.Authorization) headers.Authorization = auth.Authorization;
      const out = [];
      for (const file of files) {
        const fd = new FormData();
        fd.append('file', file);
        fd.append('folder', '');
        const res = await fetch(`${API_BASE}/file_to_url`, {
          method: 'POST',
          headers,
          body: fd,
        });
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          throw new Error(err.detail || `上传失败: ${res.status}`);
        }
        const data = await res.json();
        if (!data.url) throw new Error('上传未返回 URL');
        out.push({ name: file.name, url: data.url });
      }
      return out;
    },
    [getAuthHeaders],
  );

  const sendMessage = async () => {
    const textPart = input.trim();
    const filesSnapshot = [...pendingAttachments];
    if ((!textPart && filesSnapshot.length === 0) || loading || streaming) return;

    setLoading(true);
    setCurrentAssistantBlocks([]);
    setThinkingStatus('');

    let userMessage = textPart;
    try {
      if (filesSnapshot.length > 0) {
        const uploaded = await uploadFilesForChat(filesSnapshot);
        const lines = uploaded.map((x) => `- ${x.name}: ${x.url}`).join('\n');
        userMessage = (userMessage || '请结合下列附件回复。') + `\n\n[附件]\n${lines}`;
      }
    } catch (err) {
      console.error('附件上传失败:', err);
      setLoading(false);
      alert(err?.message || '附件上传失败');
      return;
    }

    let currentConversationId = conversationId;

    if (!currentConversationId) {
      try {
        const createBody =
          draftAgentId && typeof draftAgentId === 'string' && draftAgentId.trim()
            ? JSON.stringify({ bound_agent_id: draftAgentId.trim() })
            : '{}';
        const createResponse = await fetch(`${API_BASE}/conversations`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: createBody,
        });
        if (!createResponse.ok) throw new Error('创建对话失败');
        const newConv = await createResponse.json();
        currentConversationId = newConv.id;
        setConversation(newConv);
        // 须在 navigate 之前设置：Router 可能同步提交路由，若 defer 晚于 navigate，loadConversation 会先发起阻塞 GET
        conversationIdRef.current = currentConversationId;
        skipOutboundStreamResetOnRouteRef.current = true;
        deferConversationGetUntilStreamDoneRef.current = currentConversationId;
        navigate(`/c/${currentConversationId}`, { replace: true });
      } catch (error) {
        console.error('创建对话失败:', error);
        setLoading(false);
        return;
      }
    }

    setInput('');
    setPendingAttachments([]);

    outboundStreamAbortRef.current?.abort();
    const streamAc = new AbortController();
    outboundStreamAbortRef.current = streamAc;
    const streamConvId = currentConversationId;
    const streamAlive = () =>
      conversationIdRef.current === streamConvId && !streamAc.signal.aborted;

    setMessages((prev) => [...prev, { role: 'user', content: userMessage }]);
    setStreaming(true);
    setStreamingFromResume(false);
    setCurrentAssistantBlocks([]);

    try {
      let v2RunId = '';
      let replayFrom = 0;
      let reconnectAttempt = 0;
      let streamCompleted = false;
      let assistantMessageContent = '';
      let isNewStep = false;
      let localAssistantBlocks = [];

      const syncBlocks = () => {
        if (!streamAlive()) return;
        setCurrentAssistantBlocks([...localAssistantBlocks]);
      };

      const appendTextChunk = (chunk) => {
        if (!chunk) return;
        const last = localAssistantBlocks[localAssistantBlocks.length - 1];
        if (last && last.type === 'text') {
          last.content += chunk;
        } else {
          localAssistantBlocks = [...localAssistantBlocks, { type: 'text', content: chunk }];
        }
        syncBlocks();
      };

      const findLastToolByIndex = (index) => {
        for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
          if (localAssistantBlocks[i].type === 'tool' && localAssistantBlocks[i].index === index) return i;
        }
        return -1;
      };

      const upsertToolByIndex = (idx, name, patch) => {
        const i = findLastToolByIndex(idx);
        const existing = i >= 0 && localAssistantBlocks[i].status === 'completed';
        if (i >= 0 && !existing) {
          localAssistantBlocks[i] = { ...localAssistantBlocks[i], ...patch };
        } else {
          localAssistantBlocks = [
            ...localAssistantBlocks,
            {
              type: 'tool',
              index: idx,
              tool_name: name || '',
              status: 'pending',
              arguments: '',
              result: null,
              ...patch,
            },
          ];
        }
        syncBlocks();
      };

      const consumeReader = async (reader) => {
        const decoder = new TextDecoder('utf-8');
        let buffer = '';
        while (streamAlive()) {
          const { done, value } = await reader.read();
          if (done) break;
          if (!value) continue;
          buffer += decoder.decode(value, { stream: true });
          let newlineIndex;
          while ((newlineIndex = buffer.indexOf('\n')) !== -1) {
            const line = buffer.slice(0, newlineIndex);
            buffer = buffer.slice(newlineIndex + 1);
            if (line.trim() === '') continue;
            if (!line.startsWith('data: ')) continue;
            try {
              const jsonStr = line.slice(6).trim();
              if (!jsonStr) continue;
              replayFrom += 1;
              const data = JSON.parse(jsonStr);
              if (data.type === 'v2_run') {
                if (typeof data.run_id === 'string' && data.run_id) v2RunId = data.run_id;
                continue;
              }
              if (data.error) throw new Error(data.error);

              if (data.type === 'thinking') {
                if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
              } else if (data.type === 'checking_tools') {
                if (streamAlive()) flushSync(() => setThinkingStatus('checking_tools'));
              } else if (data.type === 'tool_call_start') {
                const idx = data.index ?? 0;
                flushSync(() => {
                  upsertToolByIndex(idx, data.name, {
                    tool_name: data.name || '',
                    status: 'pending',
                    arguments: '',
                    streaming_content: '',
                  });
                });
              } else if (data.type === 'tool_call_delta') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = {
                    ...localAssistantBlocks[i],
                    arguments: (localAssistantBlocks[i].arguments || '') + (data.arguments_delta || ''),
                  };
                  syncBlocks();
                }
              } else if (data.type === 'tool_call_ready') {
                const idx = data.index ?? 0;
                upsertToolByIndex(idx, data.name, {
                  tool_name: data.name || '',
                  arguments: data.arguments ?? '{}',
                  status: 'waiting',
                });
              } else if (data.type === 'tool_call_executing') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'running' };
                  if (streamAlive()) setThinkingStatus('tool_running');
                  syncBlocks();
                }
              } else if (data.type === 'tool_call_done') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed' };
                  if (streamAlive()) setThinkingStatus('tool_result');
                  syncBlocks();
                }
              } else if (data.type === 'tool_start') {
                if (streamAlive()) setThinkingStatus('tool_running');
                const idx = data.index;
                const toolName = data.tool_name || '';
                const toolArgs = data.arguments ?? '{}';
                if (typeof idx === 'number') {
                  upsertToolByIndex(idx, toolName, {
                    status: 'running',
                    arguments: toolArgs,
                    streaming_content: '',
                  });
                } else {
                  localAssistantBlocks = [
                    ...localAssistantBlocks,
                    {
                      type: 'tool',
                      tool_name: toolName,
                      status: 'running',
                      arguments: toolArgs,
                      result: null,
                      streaming_content: '',
                    },
                  ];
                  syncBlocks();
                }
              } else if (data.type === 'tool_stream') {
                const chunk = typeof data.chunk === 'string' ? data.chunk : '';
                if (chunk) {
                  const toolName = data.tool_name || 'local_cursor_agent';
                  for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                    const b = localAssistantBlocks[i];
                    if (b.type === 'tool' && (b.tool_name === toolName || b.name === toolName) && b.status === 'running') {
                      localAssistantBlocks[i] = {
                        ...b,
                        streaming_content: (b.streaming_content || '') + chunk,
                      };
                      break;
                    }
                  }
                  syncBlocks();
                }
              } else if (data.type === 'tool_result_chunk') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  const cur = localAssistantBlocks[i];
                  const result = mergeToolResultChunk(cur.result, data);
                  localAssistantBlocks[i] = { ...cur, result };
                  syncBlocks();
                }
              } else if (data.type === 'tool_result') {
                const idx = data.index;
                if (typeof idx === 'number') {
                  const i = findLastToolByIndex(idx);
                  if (i >= 0) {
                    localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed', result: data.result };
                  }
                } else {
                  for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                    const b = localAssistantBlocks[i];
                    if (b.type === 'tool' && (b.tool_name === data.tool_name || b.name === data.tool_name) && b.status === 'running') {
                      localAssistantBlocks[i] = { ...b, status: 'completed', result: data.result };
                      break;
                    }
                  }
                }
                if (streamAlive()) setThinkingStatus('tool_result');
                syncBlocks();
              } else if (data.type === 'step_complete') {
                if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                isNewStep = true;
              } else if (data.content) {
                if (streamAlive()) flushSync(() => setThinkingStatus(''));
                if (isNewStep) {
                  assistantMessageContent = '';
                  isNewStep = false;
                }
                assistantMessageContent += data.content;
                appendTextChunk(data.content);
              } else if (data.type === 'usage') {
                if (
                  data.usage_stats &&
                  streamAlive() &&
                  conversationIdRef.current === streamConvId &&
                  data.conversation_id === streamConvId
                ) {
                  setConversation((prev) => {
                    const next = { ...(prev || {}), usage_stats: data.usage_stats };
                    if (data.usage_run) {
                      const ur = [...(prev?.usage_runs || [])];
                      const ix = ur.findIndex((r) => r.run_id === data.usage_run.run_id);
                      if (ix >= 0) ur[ix] = data.usage_run;
                      else ur.push(data.usage_run);
                      next.usage_runs = ur;
                    }
                    return next;
                  });
                }
              } else if (data.type === 'cancelled') {
                if (!streamAlive()) return;
                streamCompleted = true;
                setCurrentAssistantBlocks([]);
                setStreaming(false);
                setStreamingFromResume(false);
                setThinkingStatus('');
                setLoading(false);
                const reloadResponse = await fetch(`${API_BASE}/conversations/${streamConvId}`, {
                  headers: getAuthHeaders(),
                  signal: streamAc.signal,
                });
                if (reloadResponse.ok && conversationIdRef.current === streamConvId) {
                  const updatedConv = await reloadResponse.json();
                  setConversation(updatedConv);
                  setMessages(rawMessagesToLocal(updatedConv.messages || []));
                  window.dispatchEvent(new Event('conversation-updated'));
                }
                return;
              } else if (data.done) {
                if (!streamAlive()) return;
                streamCompleted = true;
                setCurrentAssistantBlocks([]);
                setStreaming(false);
                setStreamingFromResume(false);
                setThinkingStatus('');

                setMessages((prev) => [...prev, { role: 'assistant', content: assistantMessageContent, blocks: mergeDocumentBlocks(localAssistantBlocks) }]);

                const reloadResponse = await fetch(`${API_BASE}/conversations/${streamConvId}`, {
                  headers: getAuthHeaders(),
                  signal: streamAc.signal,
                });
                if (reloadResponse.ok) {
                  const updatedConv = await reloadResponse.json();
                  if (conversationIdRef.current === streamConvId) {
                    setConversation(updatedConv);
                    setMessages(rawMessagesToLocal(updatedConv.messages || []));
                    window.dispatchEvent(new Event('conversation-updated'));
                  }
                }
                return;
              }
            } catch (e) {
              console.error('解析 SSE 数据失败:', e, 'Line:', line);
            }
          }
        }
      };

      while (!streamCompleted && streamAlive()) {
        const isReconnect = reconnectAttempt > 0;
        const requestPayload = isReconnect
          ? { subscribe_only: true, run_id: v2RunId, replay_from: replayFrom }
          : { message: userMessage };
        const response = await fetch(`${API_BASE}/conversations/${streamConvId}/chat_v2`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify(requestPayload),
          signal: streamAc.signal,
        });
        if (!response.ok) {
          if (response.status === 409) {
            throw new Error('该对话已有进行中的回复，请等待结束或刷新页面恢复');
          }
          if (isReconnect) throw new Error(`流重连失败(${response.status})`);
          throw new Error('发送消息失败');
        }
        if (!response.body) throw new Error('流响应缺少 body');
        await consumeReader(response.body.getReader());
        if (streamCompleted) break;
        if (!streamAlive()) break;
        if (!v2RunId) throw new Error('流中断且缺少 run_id，无法恢复');
        reconnectAttempt += 1;
        if (reconnectAttempt > CHAT_V2_RECONNECT_MAX) {
          throw new Error('流式连接中断，重连次数已达上限');
        }
        await new Promise((resolve) => setTimeout(resolve, CHAT_V2_RECONNECT_DELAY_MS));
      }
    } catch (error) {
      if (error?.name === 'AbortError' || streamAc.signal.aborted || conversationIdRef.current !== streamConvId) {
        /* 切换对话或主动中止 */
      } else {
        console.error('发送消息失败:', error);
        setMessages((prev) => [...prev, { role: 'assistant', content: `错误: ${error.message}`, blocks: [{ type: 'text', content: `错误: ${error.message}` }] }]);
      }
    } finally {
      if (outboundStreamAbortRef.current === streamAc) outboundStreamAbortRef.current = null;
      setLoading(false);
      if (deferConversationGetUntilStreamDoneRef.current === streamConvId) {
        deferConversationGetUntilStreamDoneRef.current = null;
      }
      if (conversationIdRef.current === streamConvId) {
        setStreaming(false);
        setStreamingFromResume(false);
        setCurrentAssistantBlocks([]);
        setThinkingStatus('');
      }
    }
  };

  const handleKeyPress = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (loading || streaming) return;
      if (!input.trim() && pendingAttachments.length === 0) return;
      sendMessage();
    }
  };

  /** 重新回答：从第 afterUserIndex 条 user 消息之后重新生成 assistant 回复 */
  const handleRegenerate = async (afterUserIndex) => {
    const cid = conversationId;
    if (!cid || loading || streaming) return;

    let userCount = 0;
    let truncateIdx = -1;
    for (let i = 0; i < messages.length; i++) {
      if (messages[i].role === 'user') {
        userCount++;
        if (userCount === afterUserIndex + 1) {
          truncateIdx = i;
          break;
        }
      }
    }
    if (truncateIdx < 0) return;

    setMessages((prev) => prev.slice(0, truncateIdx + 1));
    setLoading(true);
    setStreaming(true);
    setStreamingFromResume(false);
    setCurrentAssistantBlocks([]);
    setThinkingStatus('');

    outboundStreamAbortRef.current?.abort();
    const streamAc = new AbortController();
    outboundStreamAbortRef.current = streamAc;
    const streamConvId = cid;
    const streamAlive = () =>
      conversationIdRef.current === streamConvId && !streamAc.signal.aborted;

    let assistantMessageContent = '';
    let isNewStep = false;
    let localAssistantBlocks = [];

    const syncBlocks = () => {
      if (!streamAlive()) return;
      setCurrentAssistantBlocks([...localAssistantBlocks]);
    };

    const appendTextChunk = (chunk) => {
      if (!chunk) return;
      const last = localAssistantBlocks[localAssistantBlocks.length - 1];
      if (last && last.type === 'text') {
        last.content += chunk;
      } else {
        localAssistantBlocks = [...localAssistantBlocks, { type: 'text', content: chunk }];
      }
      syncBlocks();
    };

    const findLastToolByIndex = (index) => {
      for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
        if (localAssistantBlocks[i].type === 'tool' && localAssistantBlocks[i].index === index) return i;
      }
      return -1;
    };

    const upsertToolByIndex = (idx, name, patch) => {
      const i = findLastToolByIndex(idx);
      const existing = i >= 0 && localAssistantBlocks[i].status === 'completed';
      if (i >= 0 && !existing) {
        localAssistantBlocks[i] = { ...localAssistantBlocks[i], ...patch };
      } else {
        localAssistantBlocks = [
          ...localAssistantBlocks,
          { type: 'tool', index: idx, tool_name: name || '', status: 'pending', arguments: '', result: null, ...patch },
        ];
      }
      syncBlocks();
    };

    try {
      let v2RunId = '';
      let replayFrom = 0;
      let reconnectAttempt = 0;
      let streamCompleted = false;

      const consumeReader = async (reader) => {
        const decoder = new TextDecoder('utf-8');
        let buffer = '';
        while (streamAlive()) {
          const { done, value } = await reader.read();
          if (done) break;
          if (value) {
            buffer += decoder.decode(value, { stream: true });
            let newlineIndex;
            while ((newlineIndex = buffer.indexOf('\n')) !== -1) {
              const line = buffer.slice(0, newlineIndex);
              buffer = buffer.slice(newlineIndex + 1);
              if (line.trim() === '') continue;
              if (line.startsWith('data: ')) {
                try {
                  const jsonStr = line.slice(6).trim();
                  if (!jsonStr) continue;
                  replayFrom += 1;
                  const data = JSON.parse(jsonStr);
                  if (data.type === 'v2_run') {
                    if (typeof data.run_id === 'string' && data.run_id) v2RunId = data.run_id;
                    continue;
                  }
                  if (data.error) throw new Error(data.error);
                  if (data.type === 'thinking') {
                    if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                  } else if (data.type === 'checking_tools') {
                    if (streamAlive()) flushSync(() => setThinkingStatus('checking_tools'));
                  } else if (data.type === 'tool_call_start') {
                    const idx = data.index ?? 0;
                    flushSync(() =>
                      upsertToolByIndex(idx, data.name, {
                        tool_name: data.name || '',
                        status: 'pending',
                        arguments: '',
                        streaming_content: '',
                      }),
                    );
                  } else if (data.type === 'tool_call_delta') {
                    const idx = data.index ?? 0;
                    const i = findLastToolByIndex(idx);
                    if (i >= 0) {
                      localAssistantBlocks[i] = {
                        ...localAssistantBlocks[i],
                        arguments: (localAssistantBlocks[i].arguments || '') + (data.arguments_delta || ''),
                      };
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_call_ready') {
                    const idx = data.index ?? 0;
                    upsertToolByIndex(idx, data.name, {
                      tool_name: data.name || '',
                      arguments: data.arguments ?? '{}',
                      status: 'waiting',
                    });
                  } else if (data.type === 'tool_call_executing') {
                    const idx = data.index ?? 0;
                    const i = findLastToolByIndex(idx);
                    if (i >= 0) {
                      localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'running' };
                      if (streamAlive()) setThinkingStatus('tool_running');
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_call_done') {
                    const idx = data.index ?? 0;
                    const i = findLastToolByIndex(idx);
                    if (i >= 0) {
                      localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed' };
                      if (streamAlive()) setThinkingStatus('tool_result');
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_start') {
                    if (streamAlive()) setThinkingStatus('tool_running');
                    const idx = data.index;
                    const toolName = data.tool_name || '';
                    const toolArgs = data.arguments ?? '{}';
                    if (typeof idx === 'number') {
                      upsertToolByIndex(idx, toolName, { status: 'running', arguments: toolArgs, streaming_content: '' });
                    } else {
                      localAssistantBlocks = [
                        ...localAssistantBlocks,
                        {
                          type: 'tool',
                          tool_name: toolName,
                          status: 'running',
                          arguments: toolArgs,
                          result: null,
                          streaming_content: '',
                        },
                      ];
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_stream') {
                    const chunk = typeof data.chunk === 'string' ? data.chunk : '';
                    if (chunk) {
                      const toolName = data.tool_name || 'local_cursor_agent';
                      for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                        const b = localAssistantBlocks[i];
                        if (b.type === 'tool' && (b.tool_name === toolName || b.name === toolName) && b.status === 'running') {
                          localAssistantBlocks[i] = { ...b, streaming_content: (b.streaming_content || '') + chunk };
                          break;
                        }
                      }
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_result_chunk') {
                    const idx = data.index ?? 0;
                    const i = findLastToolByIndex(idx);
                    if (i >= 0) {
                      const cur = localAssistantBlocks[i];
                      const result = mergeToolResultChunk(cur.result, data);
                      localAssistantBlocks[i] = { ...cur, result };
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_result') {
                    const idx = data.index;
                    if (typeof idx === 'number') {
                      const i = findLastToolByIndex(idx);
                      if (i >= 0)
                        localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed', result: data.result };
                    } else {
                      for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                        const b = localAssistantBlocks[i];
                        if (b.type === 'tool' && (b.tool_name === data.tool_name || b.name === data.tool_name) && b.status === 'running') {
                          localAssistantBlocks[i] = { ...b, status: 'completed', result: data.result };
                          break;
                        }
                      }
                    }
                    if (streamAlive()) setThinkingStatus('tool_result');
                    syncBlocks();
                  } else if (data.type === 'step_complete') {
                    if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                    isNewStep = true;
                  } else if (data.content) {
                    if (streamAlive()) flushSync(() => setThinkingStatus(''));
                    if (isNewStep) {
                      assistantMessageContent = '';
                      isNewStep = false;
                    }
                    assistantMessageContent += data.content;
                    appendTextChunk(data.content);
                  } else if (data.type === 'usage') {
                    if (
                      data.usage_stats &&
                      streamAlive() &&
                      conversationIdRef.current === streamConvId &&
                      data.conversation_id === streamConvId
                    ) {
                      setConversation((prev) => {
                        const next = { ...(prev || {}), usage_stats: data.usage_stats };
                        if (data.usage_run) {
                          const ur = [...(prev?.usage_runs || [])];
                          const ix = ur.findIndex((r) => r.run_id === data.usage_run.run_id);
                          if (ix >= 0) ur[ix] = data.usage_run;
                          else ur.push(data.usage_run);
                          next.usage_runs = ur;
                        }
                        return next;
                      });
                    }
                  } else if (data.type === 'cancelled') {
                    if (!streamAlive()) return;
                    streamCompleted = true;
                    setCurrentAssistantBlocks([]);
                    setStreaming(false);
                    setStreamingFromResume(false);
                    setThinkingStatus('');
                    setLoading(false);
                    const reloadResponse = await fetch(`${API_BASE}/conversations/${streamConvId}`, {
                      headers: getAuthHeaders(),
                      signal: streamAc.signal,
                    });
                    if (reloadResponse.ok && conversationIdRef.current === streamConvId) {
                      const updatedConv = await reloadResponse.json();
                      setConversation(updatedConv);
                      setMessages(rawMessagesToLocal(updatedConv.messages || []));
                      window.dispatchEvent(new Event('conversation-updated'));
                    }
                    return;
                  } else if (data.done) {
                    if (!streamAlive()) return;
                    streamCompleted = true;
                    setCurrentAssistantBlocks([]);
                    setStreaming(false);
                    setStreamingFromResume(false);
                    setThinkingStatus('');
                    setMessages((prev) => [...prev, { role: 'assistant', content: assistantMessageContent, blocks: mergeDocumentBlocks(localAssistantBlocks) }]);
                    const reloadResponse = await fetch(`${API_BASE}/conversations/${streamConvId}`, {
                      headers: getAuthHeaders(),
                      signal: streamAc.signal,
                    });
                    if (reloadResponse.ok) {
                      const updatedConv = await reloadResponse.json();
                      if (conversationIdRef.current === streamConvId) {
                        setConversation(updatedConv);
                        setMessages(rawMessagesToLocal(updatedConv.messages || []));
                        window.dispatchEvent(new Event('conversation-updated'));
                      }
                    }
                    return;
                  }
                } catch (e) {
                  console.error('解析 SSE 数据失败:', e, 'Line:', line);
                }
              }
            }
          }
        }
      };

      while (!streamCompleted && streamAlive()) {
        const isReconnect = reconnectAttempt > 0;
        const requestPayload = isReconnect
          ? { subscribe_only: true, run_id: v2RunId, replay_from: replayFrom }
          : { regenerate: true, after_user_index: afterUserIndex };
        const response = await fetch(`${API_BASE}/conversations/${streamConvId}/chat_v2`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify(requestPayload),
          signal: streamAc.signal,
        });
        if (!response.ok) {
          if (isReconnect) throw new Error(`重新回答流重连失败(${response.status})`);
          throw new Error('重新回答请求失败');
        }
        if (!response.body) throw new Error('流响应缺少 body');
        await consumeReader(response.body.getReader());
        if (streamCompleted) break;
        if (!streamAlive()) break;
        if (!v2RunId) throw new Error('流中断且缺少 run_id，无法恢复');
        reconnectAttempt += 1;
        if (reconnectAttempt > CHAT_V2_RECONNECT_MAX) {
          throw new Error('重新回答流式连接中断，重连次数已达上限');
        }
        await new Promise((resolve) => setTimeout(resolve, CHAT_V2_RECONNECT_DELAY_MS));
      }
    } catch (error) {
      if (error?.name === 'AbortError' || streamAc.signal.aborted || conversationIdRef.current !== streamConvId) {
        /* 切换对话等 */
      } else {
        console.error('重新回答失败:', error);
        setMessages((prev) => [...prev, { role: 'assistant', content: `错误: ${error.message}`, blocks: [{ type: 'text', content: `错误: ${error.message}` }] }]);
      }
    } finally {
      if (outboundStreamAbortRef.current === streamAc) outboundStreamAbortRef.current = null;
      setLoading(false);
      if (conversationIdRef.current === streamConvId) {
        setStreaming(false);
        setStreamingFromResume(false);
        setCurrentAssistantBlocks([]);
        setThinkingStatus('');
      }
    }
  };

  const handleNewChat = () => {
    navigate('/');
    setConversation(null);
    setMessages([]);
  };

  const streamStatusLabel =
    currentAssistantBlocks.some((b) => b.type === 'tool' && b.status === 'running')
      ? 'calling tools'
      : thinkingStatus === 'thinking'
        ? 'thinking'
        : thinkingStatus === 'checking_tools'
          ? 'checking tools'
          : thinkingStatus === 'tool_running' || thinkingStatus === 'tool_result'
            ? 'calling tools'
            : thinkingStatus === 'awaiting_safety_confirmation'
              ? 'awaiting confirmation'
              : streamingFromResume
                ? 'resuming'
                : 'talking';

  const streamBlocks = useMemo(() => mergeDocumentBlocks(currentAssistantBlocks), [currentAssistantBlocks]);

  /**
   * 按 usage_runs 映射到每条「合并后」assistant 气泡下的本段用量。
   * last_message_index 是服务端原始 messages 下标，需经 mapRawMessageIndexToLocalAssistantIndex 对齐到界面 idx。
   */
  const usageByAssistantIdx = useMemo(() => {
    const m = {};
    const runs = conversation?.usage_runs;
    const raw = conversation?.messages;
    if (!Array.isArray(runs)) return m;
    const rawToLocal =
      Array.isArray(raw) && raw.length > 0 ? mapRawMessageIndexToLocalAssistantIndex(raw) : null;
    for (const r of runs) {
      const rawIdx = r.last_message_index;
      let localIdx = -1;
      if (rawToLocal) {
        localIdx = resolveLocalAssistantIndexFromRawUsageIndex(rawToLocal, rawIdx);
      }
      if (localIdx < 0 && typeof rawIdx === 'number' && rawIdx >= 0) {
        localIdx = rawIdx;
      }
      if (localIdx >= 0) m[localIdx] = r.usage;
    }
    return m;
  }, [conversation?.usage_runs, conversation?.messages]);

  /** Web 试点：在摘要覆盖边界插入非消息 UI（依赖 GET 会话中的 context_summaries / active） */
  /** 按原始消息条数计的上下文压缩比例，展示在最后一条助手气泡的用量旁 */
  const contextCompressMessagePercent = useMemo(
    () => getConversationContextCompressMessagePercent(conversation),
    [
      conversation,
      conversation?.active_context_summary_id,
      conversation?.context_summaries,
      conversation?.messages,
    ],
  );

  const lastAssistantMessageIndex = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i]?.role === 'assistant') return i;
    }
    return -1;
  }, [messages]);

  const contextCompressScrollToAnchorTitle = '滚动到「摘要」位置（尽量居中）';

  const scrollToContextCompressAnchor = useCallback(() => {
    scrollChatToContextCompressCentered(messagesEndRef);
  }, []);

  const contextCompressPlacement = useMemo(
    () =>
      resolveContextCompressDividerPlacement({
        messageCount: messages.length,
        rawMessages: conversation?.messages,
        contextSummaries: conversation?.context_summaries,
        activeContextSummaryId: conversation?.active_context_summary_id,
      }),
    [
      messages.length,
      conversation?.messages,
      conversation?.context_summaries,
      conversation?.active_context_summary_id,
    ],
  );

  const contextCompressLogRef = useRef({ key: null });
  useEffect(() => {
    function messagePreview(m) {
      if (!m) return '(无)';
      const role = m.role ?? '?';
      if (typeof m.content === 'string' && m.content.trim()) {
        const t = m.content.trim();
        return `[${role}] ${t.length > 300 ? `${t.slice(0, 300)}…` : t}`;
      }
      if (Array.isArray(m.blocks) && m.blocks.length > 0) {
        const parts = m.blocks.slice(0, 4).map((b) => {
          if (b.type === 'text' && typeof b.content === 'string') {
            const s = b.content;
            return `text:${s.length > 120 ? `${s.slice(0, 120)}…` : s}`;
          }
          if (b.type === 'tool') return `tool:${b.tool_name || '?'}`;
          return String(b.type);
        });
        return `[${role}] blocks×${m.blocks.length}: ${parts.join(' | ')}`;
      }
      return `[${role}] (无文本/仅结构)`;
    }

    if (!contextCompressPlacement) {
      contextCompressLogRef.current = { key: null };
      return;
    }
    const pl = contextCompressPlacement;
    const logKey =
      pl.kind === 'beforeIndex'
        ? `before:${pl.insertBeforeIndex}:${pl.coversExclusiveEndRaw ?? '?'}:${pl.visibleCount}:${pl.fullCount}`
        : pl.kind === 'insideAssistantBlocks'
          ? `inA:${pl.assistantMessageIndex}:${pl.insertBeforeBlockIndex}:${pl.coversExclusiveEndRaw}:${pl.visibleCount}`
          : `after:${pl.coversExclusiveEnd}:${pl.localInsertBeforeIndex}:${pl.visibleCount}:${pl.fullCount}`;
    if (contextCompressLogRef.current.key === logKey) return;
    contextCompressLogRef.current = { key: logKey };

    if (pl.kind === 'beforeIndex') {
      const localE = pl.insertBeforeIndex;
      const rawE = pl.coversExclusiveEndRaw;
      const lastInCompressed = localE > 0 ? messages[localE - 1] : null;
      const firstInVerbatim = localE < messages.length ? messages[localE] : null;
      console.log(
        '[context-compress] 压缩区最后一条（合并列表下标 %d）内容预览:',
        localE - 1,
        messagePreview(lastInCompressed),
      );
      console.log(
        '[context-compress] 逐字区最早一条（合并列表下标 %d；服务端原始下标 %s）内容预览:',
        localE,
        rawE != null ? String(rawE) : '?',
        messagePreview(firstInVerbatim),
      );
      console.log('[context-compress] 灰色分隔线插在这两条之间；完整对象:', {
        服务端原始逐字起点下标: rawE,
        合并列表插入下标: localE,
        压缩区最后一条: lastInCompressed,
        逐字区最早一条: firstInVerbatim,
      });
    } else if (pl.kind === 'insideAssistantBlocks') {
      const aidx = pl.assistantMessageIndex;
      const bib = pl.insertBeforeBlockIndex;
      const rawE = pl.coversExclusiveEndRaw;
      const am = messages[aidx];
      const nBlocks = Array.isArray(am?.blocks) ? am.blocks.length : 0;
      const ib = Math.min(bib, nBlocks);
      console.log(
        '[context-compress] 分界在助手气泡内：合并消息下标 %d，插在合并后第 %d 个 block 前（原始下标 %s；当前该气泡共 %d 个 block）。',
        aidx,
        ib,
        rawE != null ? String(rawE) : '?',
        nBlocks,
      );
      console.log('[context-compress] 该助手气泡预览:', messagePreview(am));
    } else {
      const rawE = pl.coversExclusiveEnd;
      const localB = pl.localInsertBeforeIndex;
      const n = messages.length;
      console.log(
        '[context-compress] 列表截断：逐字起点在合并列表中下标 %d ≥ 当前界面条数 %d（服务端原始下标 %d；原始条数 %d；合并后全量气泡 %d）。分隔线暂贴在列表末尾。',
        localB,
        pl.visibleCount,
        rawE,
        pl.fullCount,
        pl.fullLocalBubbleCount,
      );
      console.log(
        '[context-compress] 界面所见「最后一条」（合并下标 %d）内容预览:',
        n - 1,
        messagePreview(n > 0 ? messages[n - 1] : null),
      );
      console.log(
        '[context-compress] 逐字区最早一条尚未出现在当前列表中；在全量会话里从原始下标 %d（合并列表下标 %d）起为逐字区。',
        rawE,
        localB,
      );
    }
  }, [contextCompressPlacement, messages]);

  useEffect(() => {
    const aidRaw = conversation?.active_context_summary_id;
    const aid = typeof aidRaw === 'string' ? aidRaw.trim() : '';
    const sums = conversation?.context_summaries;
    const hasMeta = Boolean(aid) || (Array.isArray(sums) && sums.length > 0);
    if (!hasMeta) return;
    if (contextCompressPlacement) return;

    const nVis = messages.length;
    const rawArr = Array.isArray(conversation?.messages) ? conversation.messages : [];
    const nFullRaw = rawArr.length;
    const active = Array.isArray(sums) ? sums.find((s) => s && s.id === aid) : null;
    const e = active?.covers_exclusive_end;

    let reason = '未知';
    if (!aid) reason = '无 active_context_summary_id';
    else if (!active) reason = 'active id 在 context_summaries 中无匹配项';
    else if (typeof e !== 'number' || !Number.isFinite(e)) reason = 'covers_exclusive_end 非法';
    else if (e <= 0) reason = 'e<=0，无已摘要前缀';
    else if (e >= nFullRaw) reason = 'e>=全量原始条数（整段已摘要或无逐字尾）';
    else if (nFullRaw === 0) reason = '会话无原始 messages';
    else if (rawCoversExclusiveEndToVisualPlacement(rawArr, e) === null)
      reason = 'covers_exclusive_end 无法映射到界面位置（例如落在未展示的 system 行等）';

    console.warn('[context-compress] 有压缩元数据但未展示分隔线', {
      原因: reason,
      active_context_summary_id: aid || null,
      context_summaries_length: Array.isArray(sums) ? sums.length : 0,
      covers_exclusive_end: e,
      界面合并消息条数: nVis,
      会话全量原始条数: nFullRaw,
      active_chat_v2_run_id: conversation?.active_chat_v2_run_id ?? null,
    });
  }, [
    conversation,
    conversation?.active_context_summary_id,
    conversation?.context_summaries,
    conversation?.messages,
    conversation?.active_chat_v2_run_id,
    messages.length,
    contextCompressPlacement,
  ]);

  const renderBlock = (
    block,
    blockIdx,
    keyPrefix,
    isStreaming = false,
    regenOpts = null,
    usageHint = null,
    usageHoverTitle = null,
    compressHint = null,
    onCompressClick = null,
    compressAriaLabel = null,
  ) => {
    if (block.type === 'text') {
      return (
        <div key={`${keyPrefix}-text-${blockIdx}`} className="assistant-text-block">
          <MarkdownContent
            text={block.content}
            showCopyButton={regenOpts?.showCopyButton ?? false}
            showRegenerateButton={regenOpts?.showRegenerateButton ?? false}
            onRegenerate={regenOpts?.onRegenerate}
            regenerateDisabled={regenOpts?.disabled}
            usageHint={usageHint || undefined}
            usageHoverTitle={usageHoverTitle || undefined}
            compressHint={compressHint || undefined}
            onCompressClick={typeof onCompressClick === 'function' ? onCompressClick : undefined}
            compressAriaLabel={
              typeof compressAriaLabel === 'string' && compressAriaLabel.trim()
                ? compressAriaLabel.trim()
                : undefined
            }
          />
        </div>
      );
    }
    if (block.type === 'document_block') {
      return (
        <div key={`${keyPrefix}-doc-${blockIdx}`} className="assistant-doc-block">
          文档块
        </div>
      );
    }
    if (block.type === 'tool') {
      if (isToolPackageNav(block.tool_name)) {
        return (
          <div key={`${keyPrefix}-tool-nav-${blockIdx}`} className="tool-call-package-nav">
            {getToolPackageNavLabel(block.tool_name, block.arguments)}
          </div>
        );
      }
      return (
        <ToolBlockRenderer
          key={`${keyPrefix}-tool-${blockIdx}`}
          block={block}
          cardKey={`${keyPrefix}-tool-${blockIdx}`}
          conversationId={conversationId}
          toolCardViewMode={toolCardViewMode}
          setToolCardMode={setToolCardMode}
          stickyExpandVisibleByKey={{}}
          fileCardScrollRefs={{}}
          onSafetyDecision={undefined}
          submittingSafetyReviewId={null}
        />
      );
    }
    return null;
  };

  return (
    <div className="chat-container">
      <ConversationList onNewChat={handleNewChat} />
      <ConversationInfoModal
        open={Boolean(conversationInfoSummary)}
        onClose={() => setConversationInfoSummary(null)}
        summary={conversationInfoSummary}
        agentIds={agentIds}
      />
      <div className="chat-main">
        <div className="chat-header">
          <div className="chat-header-title-block">
            <div className="chat-header-title-row">
              <button
                type="button"
                className="chat-header-title-button"
                onClick={openConversationInfoFromHeader}
                disabled={!conversationId || conversationFetchLoading || !conversation}
                title={conversationId ? '查看对话信息' : undefined}
              >
                {conversationFetchLoading && conversationId ? '加载中…' : conversation?.title || '新对话'}
              </button>
              {showTokenUsageInChat &&
              conversation?.usage_stats &&
              !conversationFetchLoading &&
              conversationId ? (
                <UsageHoverTooltip
                  className={USAGE_HINT_INLINE_ELLIPSIS_CLASS}
                  content={formatUsageHoverDetail(conversation.usage_stats, {
                    currencyMode: usageCurrencyDisplay,
                    modelPriceReference: modelConfigSnapshot.model_price_reference,
                    selectedModelId: modelConfigSnapshot.selected_model,
                    scope: 'conversation',
                  })}
                  placement="below"
                  align="start"
                >
                  {formatConversationUsageHeaderLine(conversation.usage_stats, {
                    currencyMode: usageCurrencyDisplay,
                  })}
                </UsageHoverTooltip>
              ) : null}
            </div>
          </div>
          <div className="header-actions">
            <button onClick={() => navigate('/download')} className="admin-button">下载</button>
            <button onClick={() => navigate('/devices')} className="admin-button">在线设备</button>
            <button onClick={() => navigate('/settings')} className="admin-button">设置</button>
            <button onClick={() => navigate('/tools-test')} className="admin-button">工具测试</button>
            {ADMIN_USER_IDS.includes(user?.id) && (
              <button onClick={() => navigate('/admin')} className="admin-button">进入后台</button>
            )}
            <AccountMenu user={user} onLogout={logout} className="header-account-menu" />
          </div>
        </div>
        <div className="chat-messages">
          {conversationFetchLoading && conversationId ? (
            <div className="conversation-thread-loading" aria-busy="true" aria-label="加载对话">
              <div className="conversation-thread-loading-spinner" />
              <p>加载对话…</p>
            </div>
          ) : null}
          {!conversationFetchLoading && messages.length === 0 && !streaming && (
            <div className="empty-state">
              <p>开始新的对话吧！</p>
            </div>
          )}
          {!conversationFetchLoading &&
            messages.map((msg, idx) => {
            if (msg.role === 'user') {
              return (
                <Fragment key={`user-${idx}`}>
                  {contextCompressPlacement?.kind === 'beforeIndex' &&
                  idx === contextCompressPlacement.insertBeforeIndex ? (
                    <ContextCompressDivider
                      activeSummary={contextCompressPlacement.activeSummary}
                      rawMessages={conversation?.messages}
                    />
                  ) : null}
                  <div className="user-bubble-wrap">
                    {msg.metadata?.timestamp && (
                      <div className="user-message-time">{formatMessageTime(msg.metadata.timestamp)}</div>
                    )}
                    <div className="bubble user-bubble">{msg.content}</div>
                  </div>
                </Fragment>
              );
            }
            if (msg.role === 'assistant') {
              const afterUserIndex = messages.slice(0, idx).filter((m) => m.role === 'user').length - 1;
              const regenDisabled = !conversationId || loading || streaming || conversationFetchLoading;
              const onRegenerateForThis = afterUserIndex >= 0 ? () => handleRegenerate(afterUserIndex) : undefined;
              const canRegenerate = afterUserIndex >= 0;
              let lastTextBlockIdx = -1;
              if (msg.blocks && msg.blocks.length > 0) {
                msg.blocks.forEach((b, i) => {
                  if (b.type === 'text') lastTextBlockIdx = i;
                });
              }
              const showCompressOnThisAssistant =
                showTokenUsageInChat &&
                conversationId &&
                contextCompressMessagePercent != null &&
                idx === lastAssistantMessageIndex &&
                !streaming;
              const compressUsagePart = showCompressOnThisAssistant
                ? `${contextCompressMessagePercent}%已压缩`
                : '';
              const segmentTiny =
                showTokenUsageInChat && usageByAssistantIdx[idx]
                  ? formatUsageTiny(usageByAssistantIdx[idx], { currencyMode: usageCurrencyDisplay })
                  : '';
              const segmentUsageHoverBase =
                showTokenUsageInChat && usageByAssistantIdx[idx]
                  ? formatUsageHoverDetail(usageByAssistantIdx[idx], {
                      currencyMode: usageCurrencyDisplay,
                      modelPriceReference: modelConfigSnapshot.model_price_reference,
                      selectedModelId: modelConfigSnapshot.selected_model,
                      scope: 'segment',
                    })
                  : '';
              const ccPl = contextCompressPlacement;
              const ccInside =
                ccPl?.kind === 'insideAssistantBlocks' && ccPl.assistantMessageIndex === idx;
              const ccBlockInsert =
                ccInside && Array.isArray(msg.blocks) && msg.blocks.length > 0
                  ? Math.min(ccPl.insertBeforeBlockIndex, msg.blocks.length)
                  : -1;

              return (
                <Fragment key={`assistant-${idx}`}>
                  <div className="assistant-bubble-wrap">
                    <div className="bubble assistant-bubble">
                      <span className="bubble-role">{assistantBubbleName}</span>
                      {msg.blocks && msg.blocks.length > 0 ? (
                      <>
                        <div className="tool-cards-wrap">
                          {msg.blocks.map((block, blockIdx) => {
                            const regenOpts =
                              block.type === 'text' && blockIdx === lastTextBlockIdx
                                ? {
                                    onRegenerate: onRegenerateForThis,
                                    disabled: regenDisabled,
                                    showCopyButton: true,
                                    showRegenerateButton: canRegenerate,
                                  }
                                : null;
                            const usageHintForBlock =
                              block.type === 'text' && blockIdx === lastTextBlockIdx
                                ? segmentTiny || undefined
                                : undefined;
                            const usageHoverForBlock =
                              block.type === 'text' && blockIdx === lastTextBlockIdx
                                ? segmentUsageHoverBase || undefined
                                : undefined;
                            const compressHintForBlock =
                              block.type === 'text' && blockIdx === lastTextBlockIdx && showCompressOnThisAssistant
                                ? compressUsagePart || undefined
                                : undefined;
                            return (
                              <Fragment key={`msg-${idx}-blkwrap-${blockIdx}`}>
                                {ccInside && ccBlockInsert === blockIdx && blockIdx < msg.blocks.length ? (
                                  <ContextCompressDivider
                                    activeSummary={ccPl.activeSummary}
                                    rawMessages={conversation?.messages}
                                  />
                                ) : null}
                                {renderBlock(
                                  block,
                                  blockIdx,
                                  `msg-${idx}`,
                                  false,
                                  regenOpts,
                                  usageHintForBlock,
                                  usageHoverForBlock,
                                  compressHintForBlock,
                                  showCompressOnThisAssistant && blockIdx === lastTextBlockIdx
                                    ? scrollToContextCompressAnchor
                                    : null,
                                  showCompressOnThisAssistant && blockIdx === lastTextBlockIdx
                                    ? contextCompressScrollToAnchorTitle
                                    : null,
                                )}
                              </Fragment>
                            );
                          })}
                          {ccInside && ccBlockInsert >= msg.blocks.length ? (
                            <ContextCompressDivider
                              activeSummary={ccPl.activeSummary}
                              rawMessages={conversation?.messages}
                            />
                          ) : null}
                        </div>
                        {showTokenUsageInChat &&
                        (segmentTiny || compressUsagePart) &&
                        lastTextBlockIdx < 0 ? (
                          <div className="assistant-text-block assistant-usage-toolbar-only">
                            <MarkdownContent
                              text=""
                              usageHint={segmentTiny || undefined}
                              usageHoverTitle={segmentUsageHoverBase || undefined}
                              compressHint={compressUsagePart || undefined}
                              onCompressClick={
                                showCompressOnThisAssistant ? scrollToContextCompressAnchor : undefined
                              }
                              compressAriaLabel={
                                showCompressOnThisAssistant
                                  ? contextCompressScrollToAnchorTitle
                                  : undefined
                              }
                            />
                          </div>
                        ) : null}
                      </>
                    ) : (
                      <>
                        {ccInside && ccPl.insertBeforeBlockIndex <= 0 ? (
                          <ContextCompressDivider
                            activeSummary={ccPl.activeSummary}
                            rawMessages={conversation?.messages}
                          />
                        ) : null}
                        <div className="assistant-text-block">
                          <MarkdownContent
                            text={msg.content || ''}
                            showCopyButton
                            showRegenerateButton={canRegenerate}
                            onRegenerate={onRegenerateForThis}
                            regenerateDisabled={regenDisabled}
                            usageHint={segmentTiny || undefined}
                            usageHoverTitle={segmentUsageHoverBase || undefined}
                            compressHint={compressUsagePart || undefined}
                            onCompressClick={
                              showCompressOnThisAssistant ? scrollToContextCompressAnchor : undefined
                            }
                            compressAriaLabel={
                              showCompressOnThisAssistant
                                ? contextCompressScrollToAnchorTitle
                                : undefined
                            }
                          />
                        </div>
                      </>
                    )}
                    </div>
                  </div>
                </Fragment>
              );
            }
            return null;
          })}
          {!conversationFetchLoading &&
            contextCompressPlacement?.kind === 'afterLastVisible' &&
            messages.length > 0 ? (
              <ContextCompressDivider
                activeSummary={contextCompressPlacement.activeSummary}
                rawMessages={conversation?.messages}
              />
            ) : null}
          {!conversationFetchLoading &&
            messages.length > 0 &&
            (() => {
              const lastMsg = messages[messages.length - 1];
              const showNoAssistantReplyHint =
                !loading && !streaming && lastMsg?.role === 'user';
              const noReplyAfterUserIndex = showNoAssistantReplyHint
                ? messages.filter((m) => m.role === 'user').length - 1
                : -1;
              if (!showNoAssistantReplyHint || noReplyAfterUserIndex < 0) return null;
              const regenDisabled =
                !conversationId || loading || streaming || conversationFetchLoading;
              return (
                <div className="assistant-bubble-wrap" key="no-assistant-reply-hint">
                  <div className="bubble assistant-bubble">
                    <span className="bubble-role">{assistantBubbleName}</span>
                    <div className="tool-cards-wrap">
                      <div className="assistant-text-block assistant-empty-reply-block">
                        <MarkdownContent
                          text="Flops未回复任何内容"
                          showRegenerateButton
                          onRegenerate={() => handleRegenerate(noReplyAfterUserIndex)}
                          regenerateDisabled={regenDisabled}
                        />
                      </div>
                    </div>
                  </div>
                </div>
              );
            })()}
          {!conversationFetchLoading && streaming ? (() => {
            let streamLastTextIdx = -1;
            for (let i = 0; i < streamBlocks.length; i++) {
              if (streamBlocks[i]?.type === 'text') streamLastTextIdx = i;
            }
            const compressOnStream =
              showTokenUsageInChat &&
              conversationId &&
              contextCompressMessagePercent != null;
            const streamCompressHint = compressOnStream
              ? `${contextCompressMessagePercent}%已压缩`
              : undefined;
            return (
              <div className="assistant-bubble-wrap">
                <div className="bubble assistant-bubble">
                  <span className="bubble-role">
                    {assistantBubbleName} ({streamStatusLabel})
                  </span>
                  {streamBlocks.length > 0 ? (
                    <div className="tool-cards-wrap">
                      {streamBlocks.map((block, blockIdx) =>
                        renderBlock(
                          block,
                          blockIdx,
                          'stream',
                          true,
                          null,
                          undefined,
                          undefined,
                          block.type === 'text' && blockIdx === streamLastTextIdx
                            ? streamCompressHint
                            : undefined,
                          compressOnStream &&
                            block.type === 'text' &&
                            blockIdx === streamLastTextIdx
                            ? scrollToContextCompressAnchor
                            : null,
                          compressOnStream &&
                            block.type === 'text' &&
                            blockIdx === streamLastTextIdx
                            ? contextCompressScrollToAnchorTitle
                            : null,
                        ),
                      )}
                    </div>
                  ) : (
                    <div className="assistant-text-block">
                      <MarkdownContent
                        text={
                          currentAssistantBlocks
                            .filter((b) => b.type === 'text')
                            .map((b) => b.content)
                            .join('')
                            .trim() || (streamingFromResume ? 'Resuming…' : 'Thinking…')
                        }
                        compressHint={streamCompressHint}
                        onCompressClick={
                          compressOnStream ? scrollToContextCompressAnchor : undefined
                        }
                        compressAriaLabel={
                          compressOnStream ? contextCompressScrollToAnchorTitle : undefined
                        }
                      />
                    </div>
                  )}
                </div>
              </div>
            );
          })() : null}
          <div ref={messagesEndRef} />
        </div>
        <div className="chat-composer-wrap">
          <div className="chat-input-container">
            {pendingAttachments.length > 0 ? (
              <div className="attachment-row">
                {pendingAttachments.map((file, index) => (
                  <span key={`${file.name}-${index}`} className="attachment-chip">
                    {file.name}
                    <button
                      type="button"
                      onClick={() => handleRemoveAttachment(index)}
                      className="attachment-chip-remove"
                      aria-label={`移除 ${file.name}`}
                      disabled={loading || streaming}
                    >
                      ×
                    </button>
                  </span>
                ))}
              </div>
            ) : null}
            <div className={`composer-pill${composerStacked ? ' composer-pill--stacked' : ''}`}>
              <input
                ref={attachmentInputRef}
                type="file"
                multiple
                className="hidden-file-input"
                onChange={handleAttachmentSelected}
              />
              <button
                type="button"
                onClick={handlePickAttachments}
                className="attach-button"
                aria-label="添加附件"
                disabled={loading || streaming || conversationFetchLoading}
              >
                <svg viewBox="0 0 24 24" fill="none" className="attach-icon" aria-hidden="true">
                  <path d="M12 5V19" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
                  <path d="M5 12H19" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
                </svg>
              </button>
              <textarea
                ref={composerTextareaRef}
                className="composer-field"
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyPress={handleKeyPress}
                placeholder="输入消息..."
                disabled={loading || streaming || conversationFetchLoading}
                rows={1}
                autoComplete="off"
              />
              <button
                type="button"
                className={`send-button${loading || streaming ? ' is-stop' : ''}`}
                onClick={loading || streaming ? handleStopCurrentRun : sendMessage}
                disabled={
                  loading || streaming
                    ? false
                    : ((!input.trim() && pendingAttachments.length === 0) || conversationFetchLoading)
                }
                aria-label={loading || streaming ? '停止' : '发送'}
              >
                {loading || streaming ? '■' : '↑'}
              </button>
            </div>
          </div>
          {(modelOptions.length > 0 || token) && (
            <div className="chat-composer-model-agent-row">
              {modelOptions.length > 0 ? (
                <ModelPicker
                  menuRef={modelMenuRef}
                  isOpen={modelMenuOpen}
                  onOpenChange={setModelMenuOpen}
                  selectedModel={modelConfigSnapshot.selected_model || ''}
                  selectedModelLabel={selectedModelLabel}
                  options={modelOptions}
                  modelPriceReference={modelConfigSnapshot.model_price_reference}
                  showModelPriceInDropdown={showTokenUsageInChat}
                  onSelect={handleSelectModel}
                />
              ) : null}
              {token ? (
                <AgentPicker
                  menuRef={agentMenuRef}
                  isOpen={agentMenuOpen}
                  onOpenChange={setAgentMenuOpen}
                  readOnly={Boolean(conversationId) || agentPickerOptions.length === 0}
                  displayLabel={composerAgentLabel}
                  options={agentPickerOptions}
                  selectedAgentId={
                    conversationId
                      ? String(conversation?.bound_agent_id || '').trim()
                      : String(draftAgentId || '').trim()
                  }
                  onSelect={handleSelectAgent}
                />
              ) : null}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

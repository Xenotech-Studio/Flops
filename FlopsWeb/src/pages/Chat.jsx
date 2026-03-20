import { useState, useEffect, useRef, useMemo } from 'react';
import { flushSync } from 'react-dom';
import { useParams, useNavigate } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import {
  mergeDocumentBlocks,
  formatMessageTime,
  MarkdownContent,
  ToolBlockRenderer,
} from '../flops-chat-ui';
import '../flops-chat-ui/chat-ui.css';
import { rawMessagesToLocal } from '../utils/messageTransform.js';
import { mergeToolResultChunk } from '../utils/toolResultPatch.js';
import ConversationList from '../components/ConversationList';
import AccountMenu from '../components/AccountMenu';
import { ADMIN_USER_IDS } from '../constants.js';
import './Chat.css';

const API_BASE = '/api';
const CHAT_V2_RECONNECT_MAX = 8;
const CHAT_V2_RECONNECT_DELAY_MS = 300;

const TOOL_PACKAGE_NAV_NAMES = ['open_tool_packages', 'close_tool_packages'];

function isToolPackageNav(name) {
  return TOOL_PACKAGE_NAV_NAMES.includes(name);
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

export default function Chat() {
  const { conversationId } = useParams();
  const navigate = useNavigate();
  const { user, token, getAuthHeaders, logout } = useAuthContext();
  const [conversation, setConversation] = useState(null);
  const [messages, setMessages] = useState([]); // 本地格式：role, content, blocks?, metadata?
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [currentAssistantBlocks, setCurrentAssistantBlocks] = useState([]);
  const [thinkingStatus, setThinkingStatus] = useState('');
  const [toolCardViewMode, setToolCardViewMode] = useState({});
  const messagesEndRef = useRef(null);

  const setToolCardMode = (k, m) => setToolCardViewMode((prev) => ({ ...prev, [k]: m }));

  useEffect(() => {
    if (!token) {
      navigate('/login');
      return;
    }

    const loadConversation = async () => {
      if (conversationId) {
        try {
          const response = await fetch(`${API_BASE}/conversations/${conversationId}`, {
            headers: getAuthHeaders(),
          });
          if (!response.ok) throw new Error('对话不存在');
          const data = await response.json();
          setConversation(data);
          let localMsgs = rawMessagesToLocal(data.messages || []);
          if (data.active_chat_v2_run_id) {
            localMsgs = truncateMessagesAfterLastUser(localMsgs);
          }
          setMessages(localMsgs);
        } catch (error) {
          console.error('加载对话失败:', error);
          navigate('/');
        }
      } else {
        setConversation(null);
        setMessages([]);
      }
    };

    loadConversation();
  }, [conversationId, token, navigate, getAuthHeaders]);

  /** 页面刷新或重新打开：服务端仍标记有进行中的 chat_v2 run 时，自动订阅并回放 + 续播 */
  useEffect(() => {
    const rid = conversation?.active_chat_v2_run_id;
    if (!token || !conversationId || !rid) return;

    const ac = new AbortController();
    let cancelled = false;

    (async () => {
      setStreaming(true);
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
        while (!cancelled) {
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
                flushSync(() => setThinkingStatus('thinking'));
              } else if (data.type === 'checking_tools') {
                flushSync(() => setThinkingStatus('checking_tools'));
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
                  setThinkingStatus('tool_running');
                  syncBlocks();
                }
              } else if (data.type === 'tool_call_done') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed' };
                  setThinkingStatus('tool_result');
                  syncBlocks();
                }
              } else if (data.type === 'tool_start') {
                setThinkingStatus('tool_running');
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
                setThinkingStatus('tool_result');
                syncBlocks();
              } else if (data.type === 'step_complete') {
                flushSync(() => setThinkingStatus('thinking'));
                isNewStep = true;
              } else if (data.content) {
                flushSync(() => setThinkingStatus(''));
                if (isNewStep) {
                  assistantMessageContent = '';
                  isNewStep = false;
                }
                assistantMessageContent += data.content;
                appendTextChunk(data.content);

                const scrollContainer = messagesEndRef.current?.parentElement?.parentElement;
                if (scrollContainer) {
                  const isNearBottom =
                    scrollContainer.scrollHeight - scrollContainer.scrollTop - scrollContainer.clientHeight < 100;
                  if (isNearBottom) messagesEndRef.current?.scrollIntoView({ behavior: 'auto', block: 'nearest' });
                }
              } else if (data.done) {
                streamCompleted = true;
                setCurrentAssistantBlocks([]);
                setStreaming(false);
                setThinkingStatus('');

                setMessages((prev) => [...prev, { role: 'assistant', content: assistantMessageContent, blocks: mergeDocumentBlocks(localAssistantBlocks) }]);

                const reloadResponse = await fetch(`${API_BASE}/conversations/${conversationId}`, {
                  headers: getAuthHeaders(),
                });
                if (reloadResponse.ok) {
                  const updatedConv = await reloadResponse.json();
                  setConversation(updatedConv);
                  setMessages(rawMessagesToLocal(updatedConv.messages || []));
                  window.dispatchEvent(new Event('conversation-updated'));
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
        while (!streamCompleted && !cancelled) {
          const isReconnect = reconnectAttempt > 0;
          const requestPayload = {
            subscribe_only: true,
            run_id: v2RunId,
            replay_from: isReconnect ? replayFrom : 0,
          };
          const response = await fetch(`${API_BASE}/conversations/${conversationId}/chat_v2`, {
            method: 'POST',
            headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
            body: JSON.stringify(requestPayload),
            signal: ac.signal,
          });
          if (!response.ok) {
            if (response.status === 404) {
              const again = await fetch(`${API_BASE}/conversations/${conversationId}`, { headers: getAuthHeaders() });
              if (again.ok) {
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
          if (streamCompleted || cancelled) break;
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
        const again = await fetch(`${API_BASE}/conversations/${conversationId}`, { headers: getAuthHeaders() });
        if (again.ok) {
          const updatedConv = await again.json();
          setConversation(updatedConv);
          setMessages(rawMessagesToLocal(updatedConv.messages || []));
        }
      } finally {
        if (!cancelled) {
          setStreaming(false);
          setCurrentAssistantBlocks([]);
          setThinkingStatus('');
        }
      }
    })();

    return () => {
      cancelled = true;
      ac.abort();
      setStreaming(false);
      setCurrentAssistantBlocks([]);
      setThinkingStatus('');
    };
  }, [conversationId, conversation?.active_chat_v2_run_id, token, getAuthHeaders]);

  useEffect(() => {
    const scrollToBottom = () => {
      messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
    };
    const timeoutId = setTimeout(scrollToBottom, 100);
    return () => clearTimeout(timeoutId);
  }, [messages, currentAssistantBlocks]);

  const sendMessage = async () => {
    if (!input.trim() || loading || streaming) return;

    const userMessage = input.trim();
    setInput('');
    setLoading(true);
    setCurrentAssistantBlocks([]);
    setThinkingStatus('');

    let currentConversationId = conversationId;

    if (!currentConversationId) {
      try {
        const createResponse = await fetch(`${API_BASE}/conversations`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        });
        if (!createResponse.ok) throw new Error('创建对话失败');
        const newConv = await createResponse.json();
        currentConversationId = newConv.id;
        setConversation(newConv);
        navigate(`/c/${currentConversationId}`, { replace: true });
      } catch (error) {
        console.error('创建对话失败:', error);
        setLoading(false);
        return;
      }
    }

    setMessages((prev) => [...prev, { role: 'user', content: userMessage }]);
    setStreaming(true);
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
        while (true) {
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
                flushSync(() => setThinkingStatus('thinking'));
              } else if (data.type === 'checking_tools') {
                flushSync(() => setThinkingStatus('checking_tools'));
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
                  setThinkingStatus('tool_running');
                  syncBlocks();
                }
              } else if (data.type === 'tool_call_done') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed' };
                  setThinkingStatus('tool_result');
                  syncBlocks();
                }
              } else if (data.type === 'tool_start') {
                setThinkingStatus('tool_running');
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
                setThinkingStatus('tool_result');
                syncBlocks();
              } else if (data.type === 'step_complete') {
                flushSync(() => setThinkingStatus('thinking'));
                isNewStep = true;
              } else if (data.content) {
                flushSync(() => setThinkingStatus(''));
                if (isNewStep) {
                  assistantMessageContent = '';
                  isNewStep = false;
                }
                assistantMessageContent += data.content;
                appendTextChunk(data.content);

                const scrollContainer = messagesEndRef.current?.parentElement?.parentElement;
                if (scrollContainer) {
                  const isNearBottom =
                    scrollContainer.scrollHeight - scrollContainer.scrollTop - scrollContainer.clientHeight < 100;
                  if (isNearBottom) messagesEndRef.current?.scrollIntoView({ behavior: 'auto', block: 'nearest' });
                }
              } else if (data.done) {
                streamCompleted = true;
                setCurrentAssistantBlocks([]);
                setStreaming(false);
                setThinkingStatus('');

                setMessages((prev) => [...prev, { role: 'assistant', content: assistantMessageContent, blocks: mergeDocumentBlocks(localAssistantBlocks) }]);

                const reloadResponse = await fetch(`${API_BASE}/conversations/${currentConversationId}`, {
                  headers: getAuthHeaders(),
                });
                if (reloadResponse.ok) {
                  const updatedConv = await reloadResponse.json();
                  setConversation(updatedConv);
                  setMessages(rawMessagesToLocal(updatedConv.messages || []));
                  window.dispatchEvent(new Event('conversation-updated'));
                }
                return;
              }
            } catch (e) {
              console.error('解析 SSE 数据失败:', e, 'Line:', line);
            }
          }
        }
      };

      while (!streamCompleted) {
        const isReconnect = reconnectAttempt > 0;
        const requestPayload = isReconnect
          ? { subscribe_only: true, run_id: v2RunId, replay_from: replayFrom }
          : { message: userMessage };
        const response = await fetch(`${API_BASE}/conversations/${currentConversationId}/chat_v2`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify(requestPayload),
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
        if (!v2RunId) throw new Error('流中断且缺少 run_id，无法恢复');
        reconnectAttempt += 1;
        if (reconnectAttempt > CHAT_V2_RECONNECT_MAX) {
          throw new Error('流式连接中断，重连次数已达上限');
        }
        await new Promise((resolve) => setTimeout(resolve, CHAT_V2_RECONNECT_DELAY_MS));
      }
    } catch (error) {
      console.error('发送消息失败:', error);
      setMessages((prev) => [...prev, { role: 'assistant', content: `错误: ${error.message}`, blocks: [{ type: 'text', content: `错误: ${error.message}` }] }]);
    } finally {
      setLoading(false);
      setStreaming(false);
      setCurrentAssistantBlocks([]);
      setThinkingStatus('');
    }
  };

  const handleKeyPress = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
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
    setCurrentAssistantBlocks([]);
    setThinkingStatus('');

    let assistantMessageContent = '';
    let isNewStep = false;
    let localAssistantBlocks = [];

    const syncBlocks = () => {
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
        while (true) {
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
                  if (data.type === 'thinking') flushSync(() => setThinkingStatus('thinking'));
                  else if (data.type === 'checking_tools') flushSync(() => setThinkingStatus('checking_tools'));
                  else if (data.type === 'tool_call_start') {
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
                      setThinkingStatus('tool_running');
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_call_done') {
                    const idx = data.index ?? 0;
                    const i = findLastToolByIndex(idx);
                    if (i >= 0) {
                      localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed' };
                      setThinkingStatus('tool_result');
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_start') {
                    setThinkingStatus('tool_running');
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
                    setThinkingStatus('tool_result');
                    syncBlocks();
                  } else if (data.type === 'step_complete') {
                    flushSync(() => setThinkingStatus('thinking'));
                    isNewStep = true;
                  } else if (data.content) {
                    flushSync(() => setThinkingStatus(''));
                    if (isNewStep) {
                      assistantMessageContent = '';
                      isNewStep = false;
                    }
                    assistantMessageContent += data.content;
                    appendTextChunk(data.content);
                    const scrollContainer = messagesEndRef.current?.parentElement?.parentElement;
                    if (scrollContainer) {
                      const isNearBottom =
                        scrollContainer.scrollHeight - scrollContainer.scrollTop - scrollContainer.clientHeight < 100;
                      if (isNearBottom) messagesEndRef.current?.scrollIntoView({ behavior: 'auto', block: 'nearest' });
                    }
                  } else if (data.done) {
                    streamCompleted = true;
                    setCurrentAssistantBlocks([]);
                    setStreaming(false);
                    setThinkingStatus('');
                    setMessages((prev) => [...prev, { role: 'assistant', content: assistantMessageContent, blocks: mergeDocumentBlocks(localAssistantBlocks) }]);
                    const reloadResponse = await fetch(`${API_BASE}/conversations/${cid}`, { headers: getAuthHeaders() });
                    if (reloadResponse.ok) {
                      const updatedConv = await reloadResponse.json();
                      setConversation(updatedConv);
                      setMessages(rawMessagesToLocal(updatedConv.messages || []));
                      window.dispatchEvent(new Event('conversation-updated'));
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

      while (!streamCompleted) {
        const isReconnect = reconnectAttempt > 0;
        const requestPayload = isReconnect
          ? { subscribe_only: true, run_id: v2RunId, replay_from: replayFrom }
          : { regenerate: true, after_user_index: afterUserIndex };
        const response = await fetch(`${API_BASE}/conversations/${cid}/chat_v2`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify(requestPayload),
        });
        if (!response.ok) {
          if (isReconnect) throw new Error(`重新回答流重连失败(${response.status})`);
          throw new Error('重新回答请求失败');
        }
        if (!response.body) throw new Error('流响应缺少 body');
        await consumeReader(response.body.getReader());
        if (streamCompleted) break;
        if (!v2RunId) throw new Error('流中断且缺少 run_id，无法恢复');
        reconnectAttempt += 1;
        if (reconnectAttempt > CHAT_V2_RECONNECT_MAX) {
          throw new Error('重新回答流式连接中断，重连次数已达上限');
        }
        await new Promise((resolve) => setTimeout(resolve, CHAT_V2_RECONNECT_DELAY_MS));
      }
    } catch (error) {
      console.error('重新回答失败:', error);
      setMessages((prev) => [...prev, { role: 'assistant', content: `错误: ${error.message}`, blocks: [{ type: 'text', content: `错误: ${error.message}` }] }]);
    } finally {
      setLoading(false);
      setStreaming(false);
      setCurrentAssistantBlocks([]);
      setThinkingStatus('');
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
              : 'talking';

  const streamBlocks = useMemo(() => mergeDocumentBlocks(currentAssistantBlocks), [currentAssistantBlocks]);

  const lastAssistantIdx = (() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === 'assistant') return i;
    }
    return -1;
  })();

  const renderBlock = (block, blockIdx, keyPrefix, isStreaming = false, regenOpts = null) => {
    if (block.type === 'text') {
      return (
        <div key={`${keyPrefix}-text-${blockIdx}`} className="assistant-text-block">
          <MarkdownContent
            text={block.content}
            showCopyButton={regenOpts?.showCopyButton ?? false}
            showRegenerateButton={regenOpts?.showRegenerateButton ?? false}
            onRegenerate={regenOpts?.onRegenerate}
            regenerateDisabled={regenOpts?.disabled}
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
      <div className="chat-main">
        <div className="chat-header">
          <h2>{conversation?.title || '新对话'}</h2>
          <div className="header-actions">
            <button onClick={() => navigate('/devices')} className="admin-button">在线设备</button>
            <button onClick={() => navigate('/tools-test')} className="admin-button">工具测试</button>
            {ADMIN_USER_IDS.includes(user?.id) && (
              <button onClick={() => navigate('/admin')} className="admin-button">进入后台</button>
            )}
            <AccountMenu user={user} onLogout={logout} className="header-account-menu" />
          </div>
        </div>
        <div className="chat-messages">
          {messages.length === 0 && !streaming && (
            <div className="empty-state">
              <p>开始新的对话吧！</p>
            </div>
          )}
          {messages.map((msg, idx) => {
            if (msg.role === 'user') {
              return (
                <div key={`user-${idx}`} className="user-bubble-wrap">
                  {msg.metadata?.timestamp && (
                    <div className="user-message-time">{formatMessageTime(msg.metadata.timestamp)}</div>
                  )}
                  <div className="bubble user-bubble">{msg.content}</div>
                </div>
              );
            }
            if (msg.role === 'assistant') {
              const afterUserIndex = messages.slice(0, idx).filter((m) => m.role === 'user').length - 1;
              const isLastAssistant = idx === lastAssistantIdx;
              const regenDisabled = !conversationId || loading || streaming;
              const onRegenerateForThis = afterUserIndex >= 0 ? () => handleRegenerate(afterUserIndex) : undefined;
              const canRegenerate = afterUserIndex >= 0;
              let lastTextBlockIdx = -1;
              if (msg.blocks && msg.blocks.length > 0) {
                msg.blocks.forEach((b, i) => {
                  if (b.type === 'text') lastTextBlockIdx = i;
                });
              }
              return (
                <div key={`assistant-${idx}`} className="assistant-bubble-wrap">
                  <div className="bubble assistant-bubble">
                    <span className="bubble-role">Flops</span>
                    {msg.blocks && msg.blocks.length > 0 ? (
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
                          return renderBlock(block, blockIdx, `msg-${idx}`, false, regenOpts);
                        })}
                      </div>
                    ) : (
                      <div className="assistant-text-block">
                        <MarkdownContent
                          text={msg.content || ''}
                          showCopyButton
                          showRegenerateButton={canRegenerate}
                          onRegenerate={onRegenerateForThis}
                          regenerateDisabled={regenDisabled}
                        />
                      </div>
                    )}
                  </div>
                </div>
              );
            }
            return null;
          })}
          {streaming ? (
            <div className="assistant-bubble-wrap">
              <div className="bubble assistant-bubble">
                <span className="bubble-role">Flops ({streamStatusLabel})</span>
                {streamBlocks.length > 0 ? (
                  <div className="tool-cards-wrap">
                    {streamBlocks.map((block, blockIdx) => renderBlock(block, blockIdx, 'stream', true))}
                  </div>
                ) : (
                  <div className="assistant-text-block">
                    <MarkdownContent
                      text={
                        currentAssistantBlocks
                          .filter((b) => b.type === 'text')
                          .map((b) => b.content)
                          .join('')
                          .trim() || 'Thinking...'
                      }
                    />
                  </div>
                )}
              </div>
            </div>
          ) : null}
          <div ref={messagesEndRef} />
        </div>
        <div className="chat-input-container">
          <textarea
            className="chat-input"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyPress={handleKeyPress}
            placeholder="输入消息..."
            disabled={loading || streaming}
            rows={1}
            style={{ resize: 'none' }}
          />
          <button
            className="send-button"
            onClick={sendMessage}
            disabled={!input.trim() || loading || streaming}
          >
            {loading || streaming ? '发送中...' : '发送'}
          </button>
        </div>
      </div>
    </div>
  );
}

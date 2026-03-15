import { useState, useEffect, useRef } from 'react';
import { flushSync } from 'react-dom';
import { useParams, useNavigate } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import ConversationList from '../components/ConversationList';
import './Chat.css';

const API_BASE = '/api';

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

export default function Chat() {
  const { conversationId } = useParams();
  const navigate = useNavigate();
  const { user, token, getAuthHeaders, logout } = useAuthContext();
  const [conversation, setConversation] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [currentResponse, setCurrentResponse] = useState('');
  const [toolCalls, setToolCalls] = useState([]); // 存储工具调用状态
  const [thinkingStatus, setThinkingStatus] = useState(''); // 'thinking' | 'checking_tools' | 'tool_running' | 'tool_result' | 'awaiting_safety_confirmation' | ''
  const messagesEndRef = useRef(null);
  const conversationCreatedRef = useRef(false);

  // 创建新对话或加载现有对话
  useEffect(() => {
    if (!token) {
      navigate('/login');
      return;
    }

    const loadConversation = async () => {
      if (conversationId) {
        // 加载现有对话
        try {
          const response = await fetch(`${API_BASE}/conversations/${conversationId}`, {
            headers: getAuthHeaders(),
          });
          if (!response.ok) {
            throw new Error('对话不存在');
          }
          const data = await response.json();
          setConversation(data);
          setMessages(data.messages || []);
        } catch (error) {
          console.error('加载对话失败:', error);
          navigate('/');
        }
      } else {
        // 新对话，但先不创建，等用户发送第一条消息时再创建
        setConversation(null);
        setMessages([]);
      }
    };

    loadConversation();
  }, [conversationId, token, navigate, getAuthHeaders]);

  // 滚动到底部（优化：避免在思考文本流式输出时频繁滚动）
  useEffect(() => {
    // 只在消息列表变化或工具调用状态变化时滚动，不在思考文本更新时滚动
    // 这样可以避免工具调用气泡被顶开
    const scrollToBottom = () => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
    };
    
    // 使用 setTimeout 来批量处理滚动，避免频繁触发
    const timeoutId = setTimeout(scrollToBottom, 100);
    return () => clearTimeout(timeoutId);
  }, [messages, toolCalls]); // 移除 currentResponse 依赖，避免频繁滚动

  // 发送消息
  const sendMessage = async () => {
    if (!input.trim() || loading || streaming) return;

    const userMessage = input.trim();
    setInput('');
    setLoading(true);
    setCurrentResponse('');
    setToolCalls([]); // 清空工具调用状态
    setThinkingStatus(''); // 清空思考状态

    let currentConversationId = conversationId;

    // 如果是新对话，先创建对话
    if (!currentConversationId) {
      try {
        const createResponse = await fetch(`${API_BASE}/conversations`, {
          method: 'POST',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
        });
        if (!createResponse.ok) {
          throw new Error('创建对话失败');
        }
        const newConv = await createResponse.json();
        currentConversationId = newConv.id;
        setConversation(newConv);
        // 更新 URL，不刷新页面
        navigate(`/c/${currentConversationId}`, { replace: true });
      } catch (error) {
        console.error('创建对话失败:', error);
        setLoading(false);
        return;
      }
    }

    // 添加用户消息到界面
    const newMessages = [...messages, { role: 'user', content: userMessage }];
    setMessages(newMessages);
    setStreaming(true);

    try {
      // 发送 SSE 请求
      const response = await fetch(`${API_BASE}/conversations/${currentConversationId}/chat`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ message: userMessage }),
      });

      if (!response.ok) {
        throw new Error('发送消息失败');
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '';
      let assistantMessageContent = '';
      let isNewStep = false; // 标记是否是新步骤的开始

      // 确保每次收到数据立即处理
      const processChunk = async () => {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;

          if (value) {
            // 立即解码，不等待完整块
            buffer += decoder.decode(value, { stream: true });
            
            // 立即处理所有完整的行
            let newlineIndex;
            while ((newlineIndex = buffer.indexOf('\n')) !== -1) {
              const line = buffer.slice(0, newlineIndex);
              buffer = buffer.slice(newlineIndex + 1);
              
              if (line.trim() === '') continue;  // 跳过空行
              
              if (line.startsWith('data: ')) {
                try {
                  const jsonStr = line.slice(6).trim();
                  if (!jsonStr) continue;
                  const data = JSON.parse(jsonStr);
                  
                  if (data.error) {
                    throw new Error(data.error);
                  }
                  
                  // 处理思考状态
                  if (data.type === 'thinking') {
                    console.log('[SSE] 收到 thinking 事件，当前 thinkingStatus:', thinkingStatus);
                    flushSync(() => {
                      setThinkingStatus('thinking');
                    });
                    console.log('[SSE] 设置 thinkingStatus 为 thinking');
                  } else if (data.type === 'checking_tools') {
                    console.log('[SSE] 收到 checking_tools 事件，当前 thinkingStatus:', thinkingStatus);
                    flushSync(() => {
                      setThinkingStatus('checking_tools');
                    });
                    console.log('[SSE] 设置 thinkingStatus 为 checking_tools');
                  } else if (data.type === 'tool_call_start') {
                    const idx = data.index ?? 0;
                    const name = data.name || '';
                    flushSync(() => {
                      setThinkingStatus('');
                      setToolCalls((prev) => {
                        const findLastByIndex = (arr, index) => { for (let i = arr.length - 1; i >= 0; i--) if (arr[i].index === index) return i; return -1; };
                        const i = findLastByIndex(prev, idx);
                        const completed = i >= 0 && prev[i].status === 'completed';
                        if (i >= 0 && !completed) {
                          const next = [...prev];
                          next[i] = { ...next[i], index: idx, name, id: next[i].id || `tool_${Date.now()}_${idx}`, status: 'pending' };
                          return next;
                        }
                        return [...prev, { index: idx, name, arguments: '', status: 'pending', result: null, streaming_content: '', id: `tool_${Date.now()}_${prev.length}` }];
                      });
                    });
                  } else if (data.type === 'tool_call_delta') {
                    const idx = data.index ?? 0;
                    const delta = data.arguments_delta || '';
                    flushSync(() => {
                      setToolCalls((prev) => {
                        const findLastByIndex = (arr, index) => { for (let i = arr.length - 1; i >= 0; i--) if (arr[i].index === index) return i; return -1; };
                        const i = findLastByIndex(prev, idx);
                        if (i < 0) return prev;
                        const next = [...prev];
                        next[i] = { ...next[i], arguments: (next[i].arguments || '') + delta };
                        return next;
                      });
                    });
                  } else if (data.type === 'tool_call_ready') {
                    const idx = data.index ?? 0;
                    const name = data.name || '';
                    const args = data.arguments ?? '{}';
                    flushSync(() => {
                      setThinkingStatus('');
                      setToolCalls((prev) => {
                        const findLastByIndex = (arr, index) => { for (let i = arr.length - 1; i >= 0; i--) if (arr[i].index === index) return i; return -1; };
                        const i = findLastByIndex(prev, idx);
                        if (i >= 0) {
                          const next = [...prev];
                          next[i] = { ...next[i], index: idx, name: name || next[i].name, arguments: args, status: 'waiting' };
                          return next;
                        }
                        return [...prev, { index: idx, name, status: 'waiting', arguments: args, streaming_content: '', id: `tool_${Date.now()}_${prev.length}` }];
                      });
                    });
                  } else if (data.type === 'tool_call_executing') {
                    const idx = data.index ?? 0;
                    flushSync(() => {
                      setThinkingStatus('tool_running');
                      setToolCalls((prev) => {
                        const findLastByIndex = (arr, index) => { for (let i = arr.length - 1; i >= 0; i--) if (arr[i].index === index) return i; return -1; };
                        const i = findLastByIndex(prev, idx);
                        if (i < 0) return prev;
                        const next = [...prev];
                        next[i] = { ...next[i], status: 'running' };
                        return next;
                      });
                    });
                  } else if (data.type === 'tool_call_done') {
                    const idx = data.index ?? 0;
                    const success = data.success !== false;
                    flushSync(() => {
                      setThinkingStatus('tool_result');
                      setToolCalls((prev) => {
                        const findLastByIndex = (arr, index) => { for (let i = arr.length - 1; i >= 0; i--) if (arr[i].index === index) return i; return -1; };
                        const i = findLastByIndex(prev, idx);
                        if (i < 0) return prev;
                        const next = [...prev];
                        next[i] = { ...next[i], status: 'completed', result: next[i].result, success };
                        return next;
                      });
                    });
                  } else if (data.type === 'tool_start') {
                    const idx = data.index;
                    const toolName = data.tool_name || '';
                    const toolArgs = data.arguments ?? '{}';
                    flushSync(() => {
                      setThinkingStatus('tool_running');
                      setToolCalls((prev) => {
                        if (typeof idx !== 'number') {
                          return [...prev, { id: `tool_${Date.now()}_${prev.length}`, tool_name: toolName, arguments: toolArgs, status: 'running', result: null, streaming_content: '' }];
                        }
                        const findLastByIndex = (arr, index) => { for (let i = arr.length - 1; i >= 0; i--) if (arr[i].index === index) return i; return -1; };
                        const i = findLastByIndex(prev, idx);
                        const completed = i >= 0 && prev[i].status === 'completed';
                        if (i >= 0 && !completed) {
                          const next = [...prev];
                          next[i] = { ...next[i], index: idx, name: toolName, arguments: toolArgs, status: 'running' };
                          return next;
                        }
                        return [...prev, { index: idx, name: toolName, arguments: toolArgs, status: 'running', result: null, streaming_content: '', id: `tool_${Date.now()}_${prev.length}` }];
                      });
                    });
                  } else if (data.type === 'tool_stream') {
                    // 工具执行过程中的流式输出（如 local_cursor_agent）
                    const chunk = typeof data.chunk === 'string' ? data.chunk : '';
                    if (!chunk) return;
                    flushSync(() => {
                      setToolCalls((prev) => {
                        const updated = [...prev];
                        for (let i = updated.length - 1; i >= 0; i--) {
                          if ((updated[i].tool_name === (data.tool_name || 'local_cursor_agent') || updated[i].name === (data.tool_name || 'local_cursor_agent')) && updated[i].status === 'running') {
                            const cur = updated[i].streaming_content || '';
                            let next;
                            if (chunk.startsWith(cur)) next = chunk;
                            else if (cur.endsWith(chunk) || chunk === cur) next = cur;
                            else next = cur + chunk;
                            updated[i] = { ...updated[i], streaming_content: next };
                            break;
                          }
                        }
                        return updated;
                      });
                    });
                  } else if (data.type === 'tool_result_chunk') {
                    const idx = data.index ?? 0;
                    const stdoutAppend = data.stdout_append;
                    const setObj = data.set;
                    flushSync(() => {
                      setToolCalls((prev) => {
                        const findLastByIndex = (arr, index) => { for (let i = arr.length - 1; i >= 0; i--) if (arr[i].index === index) return i; return -1; };
                        const i = findLastByIndex(prev, idx);
                        if (i < 0) return prev;
                        const cur = prev[i];
                        let result = cur.result != null && typeof cur.result === 'object' ? { ...cur.result } : {};
                        if (typeof stdoutAppend === 'string') {
                          result.stdout = (result.stdout || '') + stdoutAppend;
                        }
                        if (setObj != null && typeof setObj === 'object') {
                          result = { ...result, ...setObj };
                        }
                        const next = [...prev];
                        next[i] = { ...cur, result };
                        return next;
                      });
                    });
                  } else if (data.type === 'tool_result') {
                    const idx = data.index;
                    flushSync(() => {
                      setThinkingStatus('tool_result');
                      setToolCalls((prev) => {
                        const updated = [...prev];
                        if (typeof idx === 'number') {
                          const findLastByIndex = (arr, index) => { for (let i = arr.length - 1; i >= 0; i--) if (arr[i].index === index) return i; return -1; };
                          const i = findLastByIndex(prev, idx);
                          if (i >= 0) updated[i] = { ...updated[i], status: 'completed', result: data.result };
                        } else {
                          for (let i = updated.length - 1; i >= 0; i--) {
                            if ((updated[i].tool_name === data.tool_name || updated[i].name === data.tool_name) && updated[i].status === 'running') {
                              updated[i] = { ...updated[i], status: 'completed', result: data.result };
                              break;
                            }
                          }
                        }
                        return updated;
                      });
                    });
                  } else if (data.type === 'step_complete') {
                    // 步骤完成信号：立即重新加载对话，确保前一步骤已保存到 messages 中
                    // 这样新步骤的内容就会显示在旧步骤之后
                    // 注意：保留 currentResponse 和 thinkingStatus，因为当前步骤的内容可能还在流式输出中
                    console.log('[step_complete] 收到步骤完成信号，重新加载对话');
                    console.log('[step_complete] 当前 messages 数量:', messages.length);
                    console.log('[step_complete] 当前 currentResponse 长度:', currentResponse.length);
                    console.log('[step_complete] 当前 thinkingStatus:', thinkingStatus);
                    // 保存当前的思考状态，避免在重新加载时丢失
                    const currentThinkingStatus = thinkingStatus;
                    
                    // 立即设置默认思考状态，确保用户看到反馈
                    // 这样即使后续的 thinking 事件在重新加载期间到达，也能看到状态
                    flushSync(() => {
                      setThinkingStatus('thinking');
                    });
                    
                    const reloadResponse = await fetch(`${API_BASE}/conversations/${currentConversationId}`, {
                      headers: getAuthHeaders(),
                    });
                    if (reloadResponse.ok) {
                      const updatedConv = await reloadResponse.json();
                      console.log('[step_complete] 重新加载后 messages 数量:', updatedConv.messages?.length || 0);
                      // 合并已保存的消息和当前正在流式输出的内容
                      // 确保所有步骤都能显示
                      setMessages(updatedConv.messages || []);
                      // 清空工具调用状态，因为已经保存到 messages 中了
                      setToolCalls([]);
                      // 清空当前响应内容，为下一轮循环做准备
                      setCurrentResponse('');
                      // 恢复思考状态（如果存在），因为下一轮循环可能已经开始
                      // 注意：如果 currentThinkingStatus 存在，使用它；否则保持刚才设置的默认状态
                      // 但是，如果后续收到 thinking 或 checking_tools 事件，会更新这个状态
                      // 所以这里不需要强制恢复，让后续的事件来更新状态
                      if (currentThinkingStatus) {
                        console.log('[step_complete] 恢复思考状态:', currentThinkingStatus);
                        flushSync(() => {
                          setThinkingStatus(currentThinkingStatus);
                        });
                      } else {
                        // 如果没有保存的思考状态，保持刚才设置的默认思考状态
                        // 这样即使后续的 thinking 或 checking_tools 事件还没到达，用户也能看到反馈
                        console.log('[step_complete] 没有保存的思考状态，保持默认思考状态');
                        // 状态已经在上面设置了，这里不需要再次设置
                      }
                      // 注意：后续的 thinking 或 checking_tools 事件会更新这个状态
                      console.log('[step_complete] step_complete 处理完成，当前 thinkingStatus:', thinkingStatus);
                      // 标记下一个 content 是新步骤的开始
                      isNewStep = true;
                    }
                  } else if (data.content) {
                    // 普通内容消息（当前步骤的说话内容流式输出）
                    flushSync(() => setThinkingStatus(''));
                    // 如果这是新步骤的第一个内容，清空之前的内容
                    if (isNewStep) {
                      // 这是新步骤的开始，清空 currentResponse 和 assistantMessageContent 开始累积新内容
                      setCurrentResponse('');
                      assistantMessageContent = '';
                      isNewStep = false;
                    }
                    
                    assistantMessageContent += data.content;
                    // 立即更新 UI（但不触发滚动）
                    setCurrentResponse(assistantMessageContent);
                    
                    // 只在内容更新时，如果用户已经在底部附近，才滚动
                    // 这样可以避免工具调用气泡被顶开
                    const scrollContainer = messagesEndRef.current?.parentElement?.parentElement;
                    if (scrollContainer) {
                      const isNearBottom = scrollContainer.scrollHeight - scrollContainer.scrollTop - scrollContainer.clientHeight < 100;
                      if (isNearBottom) {
                        // 用户已经在底部附近，可以滚动
                        messagesEndRef.current?.scrollIntoView({ behavior: 'auto', block: 'nearest' });
                      }
                    }
                  } else if (data.done) {
                    // 流式传输完成
                    // 先清空流式状态，避免在重新加载前显示混乱
                    setCurrentResponse('');
                    setStreaming(false);
                    setToolCalls([]); // 清空工具调用状态
                    setThinkingStatus(''); // 清空思考状态
                    
                    // 临时添加最终消息到列表（在重新加载前显示）
                    const finalMessage = { role: 'assistant', content: assistantMessageContent };
                    setMessages((prev) => [...prev, finalMessage]);
                    
                    // 重新加载对话以获取最新状态
                    const reloadResponse = await fetch(`${API_BASE}/conversations/${currentConversationId}`, {
                      headers: getAuthHeaders(),
                    });
                    if (reloadResponse.ok) {
                      const updatedConv = await reloadResponse.json();
                      setConversation(updatedConv);
                      setMessages(updatedConv.messages || []);
                      window.dispatchEvent(new Event('conversation-updated'));
                    }
                    assistantMessageContent = '';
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
      
      await processChunk();
    } catch (error) {
      console.error('发送消息失败:', error);
      setMessages((prev) => [...prev, { role: 'assistant', content: `错误: ${error.message}` }]);
    } finally {
      setLoading(false);
      setStreaming(false);
      setCurrentResponse('');
      setToolCalls([]);
      setThinkingStatus(''); // 清空思考状态
    }
  };

  const handleKeyPress = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  };

  const handleNewChat = () => {
    navigate('/');
    setConversation(null);
    setMessages([]);
    setCurrentResponse('');
  };

  const streamStatusBracketLabel =
    toolCalls.some((tc) => tc.status === 'running')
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

  return (
    <div className="chat-container">
      <ConversationList onNewChat={handleNewChat} />
      <div className="chat-main">
        <div className="chat-header">
          <h2>{conversation?.title || '新对话'}</h2>
          <div className="header-actions">
            <span className="user-name">{user?.nickname || user?.id}</span>
            <button onClick={() => navigate('/devices')} className="admin-button">在线设备</button>
            <button onClick={() => navigate('/tools-test')} className="admin-button">工具测试</button>
            {user?.id === 'steven' && (
              <button onClick={() => navigate('/admin')} className="admin-button">进入后台</button>
            )}
            <button onClick={logout} className="logout-button">退出</button>
          </div>
        </div>
        <div className="chat-messages">
          {messages.length === 0 && !streaming && (
            <div className="empty-state">
              <p>开始新的对话吧！</p>
            </div>
          )}
          {messages.map((msg, index) => {
            // 渲染消息内容
            const renderMessage = () => {
              // 如果是 assistant 消息且包含 tool_calls，显示工具调用
              if (msg.role === 'assistant' && msg.tool_calls && msg.tool_calls.length > 0) {
                return (
                  <div className="tool-calls-container">
                    {msg.content && (
                      <div className="message-content">{msg.content}</div>
                    )}
                    <div className="tool-calls">
                      {msg.tool_calls.map((toolCall, tcIndex) => {
                        const toolName = toolCall.function?.name || 'unknown';
                        const toolArgs = toolCall.function?.arguments;
                        if (isToolPackageNav(toolName)) {
                          return (
                            <div key={toolCall.id || tcIndex} className="tool-call-package-nav">
                              {getToolPackageNavLabel(toolName, toolArgs)}
                            </div>
                          );
                        }
                        // 查找对应的 tool 响应
                        const toolResponse = messages
                          .slice(index + 1)
                          .find(m => m.role === 'tool' && m.tool_call_id === toolCall.id);
                        
                        return (
                          <div key={toolCall.id || tcIndex} className="tool-call completed">
                            <div className="tool-call-header">
                              <span className="tool-icon">🔧</span>
                              <span className="tool-name">{toolName}</span>
                              <span className="tool-status completed">✓ 完成</span>
                            </div>
                            {toolArgs && toolArgs !== '{}' && (
                              <div className="tool-arguments">
                                <span className="tool-label">参数:</span>
                                <code>
                                  {(() => {
                                    try {
                                      const args = typeof toolArgs === 'string'
                                        ? JSON.parse(toolArgs)
                                        : toolArgs;
                                      return JSON.stringify(args, null, 2);
                                    } catch (e) {
                                      return toolArgs;
                                    }
                                  })()}
                                </code>
                              </div>
                            )}
                            {toolResponse && (
                              <div className="tool-result">
                                <span className="tool-label">结果:</span>
                                <pre>
                                  {(() => {
                                    try {
                                      const content = typeof toolResponse.content === 'string'
                                        ? JSON.parse(toolResponse.content)
                                        : toolResponse.content;
                                      return JSON.stringify(content, null, 2);
                                    } catch (e) {
                                      return toolResponse.content;
                                    }
                                  })()}
                                </pre>
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  </div>
                );
              }
              
              // 如果是 tool 消息，不单独显示（已经在 assistant 消息中显示了）
              if (msg.role === 'tool') {
                return null;
              }
              
              // 普通消息
              return <div className="message-content">{msg.content || ''}</div>;
            };

            const content = renderMessage();
            if (content === null) return null; // 跳过 tool 消息的单独显示

            // 检查是否包含工具调用，如果是则添加 with-tool-calls 类名
            const hasToolCalls = msg.role === 'assistant' && msg.tool_calls && msg.tool_calls.length > 0;
            const messageClassName = `message ${msg.role}${hasToolCalls ? ' with-tool-calls' : ''}`;

            return (
            <div key={index} className={messageClassName}>
                {content}
            </div>
            );
          })}
          {/* 显示流式传输中的工具调用状态（只在有工具调用且不在 messages 中时显示） */}
          {toolCalls.length > 0 && (() => {
            // 检查这些工具调用是否已经在 messages 中保存了
            // 如果已经保存，就不显示流式版本，避免重复
            const lastAssistantMsg = messages.filter(m => m.role === 'assistant' && m.tool_calls).pop();
            if (lastAssistantMsg && lastAssistantMsg.tool_calls) {
              // 检查 toolCalls 中的工具是否都在 lastAssistantMsg.tool_calls 中
              const allToolCallsSaved = toolCalls.every(tc => 
                lastAssistantMsg.tool_calls.some(savedTc => 
                  savedTc.function?.name === (tc.name ?? tc.tool_name)
                )
              );
              if (allToolCallsSaved) {
                // 所有工具调用都已保存，不显示流式版本
                return null;
              }
            }
            
            return (
              <div className="message assistant with-tool-calls">
                <div className="tool-calls-container">
                  <div className="message-content message-role-label">Flops ({streamStatusBracketLabel})</div>
                  {/* 显示工具调用前的思考文本（如果有） */}
                  {currentResponse && (
                    <div className="message-content">{currentResponse}</div>
                  )}
                  {/* 显示工具调用 */}
                  <div className="tool-calls">
                  {toolCalls.map((toolCall) => {
                    const displayName = toolCall.name ?? toolCall.tool_name;
                    if (isToolPackageNav(displayName)) {
                      return (
                        <div key={toolCall.id} className="tool-call-package-nav">
                          {getToolPackageNavLabel(displayName, toolCall.arguments)}
                        </div>
                      );
                    }
                    const statusLabel = toolCall.status === 'pending' ? '⋯ 参数生成中' : toolCall.status === 'waiting' ? '⋯ 等待执行' : toolCall.status === 'running' ? '执行中...' : toolCall.status === 'completed' ? '✓ 完成' : '';
                    return (
                    <div key={toolCall.id} className={`tool-call ${toolCall.status}`}>
                      <div className="tool-call-header">
                        <span className="tool-icon">🔧</span>
                        <span className="tool-name">{displayName}</span>
                        {statusLabel && (
                          <span className={`tool-status ${toolCall.status === 'completed' ? 'completed' : ''}`}>{statusLabel}</span>
                        )}
                      </div>
                      {toolCall.arguments && toolCall.arguments !== '{}' && (
                        <div className="tool-arguments tool-arguments-single-line">
                          <span className="tool-label">参数:</span>
                          <code className="tool-arguments-code" title={typeof toolCall.arguments === 'string' ? toolCall.arguments : JSON.stringify(toolCall.arguments)}>
                            {(() => {
                              try {
                                const args = typeof toolCall.arguments === 'string'
                                  ? JSON.parse(toolCall.arguments)
                                  : toolCall.arguments;
                                const str = JSON.stringify(args);
                                return str.length > 120 ? str.slice(0, 120) + '…' : str;
                              } catch (e) {
                                const s = String(toolCall.arguments);
                                return s.length > 120 ? s.slice(0, 120) + '…' : s;
                              }
                            })()}
                          </code>
                        </div>
                      )}
                      {(toolCall.streaming_content || (toolCall.result && (toolCall.result.stdout != null || toolCall.result.progress != null))) && (
                        <div className="tool-streaming-result">
                          <span className="tool-label">输出:</span>
                          <pre className="tool-streaming-pre">
                            {toolCall.result && toolCall.result.stdout != null
                              ? toolCall.result.stdout
                              : toolCall.streaming_content || ''}
                            {toolCall.result && toolCall.result.progress != null && (
                              <span className="tool-progress"> progress: {(toolCall.result.progress * 100).toFixed(0)}%{toolCall.result.message ? ` — ${toolCall.result.message}` : ''}</span>
                            )}
                          </pre>
                        </div>
                      )}
                      {toolCall.result && toolCall.status === 'completed' && (
                        <div className="tool-result">
                          <span className="tool-label">结果:</span>
                          <pre>{JSON.stringify(toolCall.result, null, 2)}</pre>
                        </div>
                      )}
                    </div>
                  );
                  })}
                  </div>
                </div>
              </div>
            );
          })()}
          {/* 显示思考状态 */}
          {/* 显示条件：streaming 为 true，且有思考状态，且没有正在显示的内容，且没有正在执行的工具调用 */}
          {/* 注意：如果有工具调用在执行，应该显示工具调用气泡，而不是思考状态 */}
          {(() => {
            const shouldShow = streaming && thinkingStatus && !currentResponse && (
              toolCalls.length === 0 || toolCalls.every(tc => tc.status === 'completed')
            );
            if (shouldShow) {
              console.log('[UI] 显示思考状态:', thinkingStatus, 'streaming:', streaming, 'currentResponse:', currentResponse, 'toolCalls.length:', toolCalls.length);
            }
            return shouldShow;
          })() && (
            <div className="message assistant">
              <div className="message-content message-role-label">Flops ({streamStatusBracketLabel})</div>
              <div className="message-content thinking-status">
                {thinkingStatus === 'thinking' && '🤔 思考中...'}
                {thinkingStatus === 'checking_tools' && '🔍 检查工具调用...'}
              </div>
            </div>
          )}
          {/* 显示流式传输中的最终回答（只在没有工具调用时显示，确保在最后） */}
          {streaming && currentResponse && toolCalls.length === 0 && (
            <div className="message assistant">
              <div className="message-content message-role-label">Flops ({streamStatusBracketLabel})</div>
              <div className="message-content">{currentResponse}</div>
            </div>
          )}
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


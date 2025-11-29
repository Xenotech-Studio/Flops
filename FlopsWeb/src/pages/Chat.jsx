import { useState, useEffect, useRef } from 'react';
import { flushSync } from 'react-dom';
import { useParams, useNavigate } from 'react-router-dom';
import { useAuth } from '../contexts/AuthContext';
import ConversationList from '../components/ConversationList';
import './Chat.css';

const API_BASE = '/api';

export default function Chat() {
  const { conversationId } = useParams();
  const navigate = useNavigate();
  const { user, token, getAuthHeaders, logout } = useAuth();
  const [conversation, setConversation] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [currentResponse, setCurrentResponse] = useState('');
  const [toolCalls, setToolCalls] = useState([]); // 存储工具调用状态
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

  // 滚动到底部
  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, currentResponse, toolCalls]);

  // 发送消息
  const sendMessage = async () => {
    if (!input.trim() || loading || streaming) return;

    const userMessage = input.trim();
    setInput('');
    setLoading(true);
    setCurrentResponse('');
    setToolCalls([]); // 清空工具调用状态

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
                  
                  // 处理工具调用状态
                  if (data.type === 'tool_start') {
                    flushSync(() => {
                      setToolCalls((prev) => {
                        const newToolCall = {
                          id: `tool_${Date.now()}_${prev.length}`,
                          tool_name: data.tool_name,
                          arguments: data.arguments,
                          status: 'running',
                          result: null,
                        };
                        return [...prev, newToolCall];
                      });
                    });
                  } else if (data.type === 'tool_result') {
                    flushSync(() => {
                      setToolCalls((prev) => {
                        // 找到最近一个相同工具名且状态为running的工具调用
                        const updated = [...prev];
                        for (let i = updated.length - 1; i >= 0; i--) {
                          if (updated[i].tool_name === data.tool_name && updated[i].status === 'running') {
                            updated[i] = {
                              ...updated[i],
                              status: 'completed',
                              result: data.result,
                            };
                            break;
                          }
                        }
                        return updated;
                      });
                    });
                  } else if (data.content) {
                    // 普通内容消息
                    assistantMessageContent += data.content;
                    // 立即更新 UI
                    setCurrentResponse(assistantMessageContent);
                  } else if (data.done) {
                    // 流式传输完成
                    const finalMessage = { role: 'assistant', content: assistantMessageContent };
                    setMessages((prev) => [...prev, finalMessage]);
                    setCurrentResponse('');
                    setStreaming(false);
                    setToolCalls([]); // 清空工具调用状态
                    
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

  return (
    <div className="chat-container">
      <ConversationList onNewChat={handleNewChat} />
      <div className="chat-main">
        <div className="chat-header">
          <h2>{conversation?.title || '新对话'}</h2>
          <div className="header-actions">
            <span className="user-name">{user?.nickname || user?.id}</span>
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
                        // 查找对应的 tool 响应
                        const toolResponse = messages
                          .slice(index + 1)
                          .find(m => m.role === 'tool' && m.tool_call_id === toolCall.id);
                        
                        return (
                          <div key={toolCall.id || tcIndex} className="tool-call completed">
                            <div className="tool-call-header">
                              <span className="tool-icon">🔧</span>
                              <span className="tool-name">{toolCall.function?.name || 'unknown'}</span>
                              <span className="tool-status completed">✓ 完成</span>
                            </div>
                            {toolCall.function?.arguments && toolCall.function.arguments !== '{}' && (
                              <div className="tool-arguments">
                                <span className="tool-label">参数:</span>
                                <code>
                                  {(() => {
                                    try {
                                      const args = typeof toolCall.function.arguments === 'string'
                                        ? JSON.parse(toolCall.function.arguments)
                                        : toolCall.function.arguments;
                                      return JSON.stringify(args, null, 2);
                                    } catch (e) {
                                      return toolCall.function.arguments;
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

            return (
              <div key={index} className={`message ${msg.role}`}>
                {content}
              </div>
            );
          })}
          {/* 显示流式传输中的工具调用状态 */}
          {toolCalls.length > 0 && (
            <div className="message assistant tool-calls-container">
              {currentResponse && (
                <div className="message-content">{currentResponse}</div>
              )}
              <div className="tool-calls">
                {toolCalls.map((toolCall) => (
                  <div key={toolCall.id} className={`tool-call ${toolCall.status}`}>
                    <div className="tool-call-header">
                      <span className="tool-icon">🔧</span>
                      <span className="tool-name">{toolCall.tool_name}</span>
                      {toolCall.status === 'running' && (
                        <span className="tool-status">执行中...</span>
                      )}
                      {toolCall.status === 'completed' && (
                        <span className="tool-status completed">✓ 完成</span>
                      )}
                    </div>
                    {toolCall.arguments && toolCall.arguments !== '{}' && (
                      <div className="tool-arguments">
                        <span className="tool-label">参数:</span>
                        <code>
                          {(() => {
                            try {
                              const args = typeof toolCall.arguments === 'string'
                                ? JSON.parse(toolCall.arguments)
                                : toolCall.arguments;
                              return JSON.stringify(args, null, 2);
                            } catch (e) {
                              return toolCall.arguments;
                            }
                          })()}
                        </code>
                      </div>
                    )}
                    {toolCall.result && toolCall.status === 'completed' && (
                      <div className="tool-result">
                        <span className="tool-label">结果:</span>
                        <pre>{JSON.stringify(toolCall.result, null, 2)}</pre>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}
          {streaming && currentResponse && (
            <div className="message assistant">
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


import { useState, useEffect, useRef } from 'react';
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
  }, [messages, currentResponse]);

  // 发送消息
  const sendMessage = async () => {
    if (!input.trim() || loading || streaming) return;

    const userMessage = input.trim();
    setInput('');
    setLoading(true);
    setCurrentResponse('');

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
      const decoder = new TextDecoder();
      let buffer = '';
      let assistantMessageContent = '';

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() || '';

        for (const line of lines) {
          if (line.startsWith('data: ')) {
            try {
              const data = JSON.parse(line.slice(6));
              if (data.error) {
                throw new Error(data.error);
              }
              if (data.content) {
                assistantMessageContent += data.content;
                setCurrentResponse(assistantMessageContent);
              }
              if (data.done) {
                // 流式传输完成，保存消息
                const finalMessage = { role: 'assistant', content: assistantMessageContent };
                setMessages((prev) => [...prev, finalMessage]);
                setCurrentResponse('');
                
                // 重新加载对话以获取最新状态（包括标题等）
                const reloadResponse = await fetch(`${API_BASE}/conversations/${currentConversationId}`, {
                  headers: getAuthHeaders(),
                });
                if (reloadResponse.ok) {
                  const updatedConv = await reloadResponse.json();
                  setConversation(updatedConv);
                  // 使用服务器返回的消息列表（确保一致性）
                  setMessages(updatedConv.messages || []);
                  // 触发对话列表更新
                  window.dispatchEvent(new Event('conversation-updated'));
                }
                assistantMessageContent = '';
              }
            } catch (e) {
              console.error('解析 SSE 数据失败:', e);
            }
          }
        }
      }
    } catch (error) {
      console.error('发送消息失败:', error);
      setMessages((prev) => [...prev, { role: 'assistant', content: `错误: ${error.message}` }]);
    } finally {
      setLoading(false);
      setStreaming(false);
      setCurrentResponse('');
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
          {messages.map((msg, index) => (
            <div key={index} className={`message ${msg.role}`}>
              <div className="message-content">{msg.content}</div>
            </div>
          ))}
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


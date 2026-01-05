import { useState, useEffect } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import './ConversationList.css';

const API_BASE = '/api';

export default function ConversationList({ onNewChat }) {
  const navigate = useNavigate();
  const { conversationId } = useParams();
  const { token, getAuthHeaders } = useAuthContext();
  const [conversations, setConversations] = useState([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    if (!token) return;
    loadConversations();
    
    // 监听对话更新事件
    const handleUpdate = () => {
      loadConversations();
    };
    window.addEventListener('conversation-updated', handleUpdate);
    window.addEventListener('conversation-changed', handleUpdate);
    
    return () => {
      window.removeEventListener('conversation-updated', handleUpdate);
      window.removeEventListener('conversation-changed', handleUpdate);
    };
  }, [token]);

  const loadConversations = async () => {
    try {
      setLoading(true);
      const response = await fetch(`${API_BASE}/conversations`, {
        headers: getAuthHeaders(),
      });
      if (response.ok) {
        const data = await response.json();
        setConversations(data);
      }
    } catch (error) {
      console.error('加载对话列表失败:', error);
    } finally {
      setLoading(false);
    }
  };

  const handleConversationClick = (id) => {
    navigate(`/c/${id}`);
  };

  const handleDeleteConversation = async (e, id) => {
    e.stopPropagation();
    if (!confirm('确定要删除这个对话吗？')) return;

    try {
      const response = await fetch(`${API_BASE}/conversations/${id}`, {
        method: 'DELETE',
        headers: getAuthHeaders(),
      });
      if (response.ok) {
        setConversations((prev) => prev.filter((c) => c.id !== id));
        if (conversationId === id) {
          navigate('/');
        }
      }
    } catch (error) {
      console.error('删除对话失败:', error);
    }
  };

  return (
    <div className="conversation-list">
      <div className="conversation-list-header">
        <button className="new-chat-button" onClick={onNewChat}>
          + 新对话
        </button>
      </div>
      <div className="conversation-list-content">
        {loading ? (
          <div className="loading">加载中...</div>
        ) : conversations.length === 0 ? (
          <div className="empty">还没有对话</div>
        ) : (
          conversations.map((conv) => (
            <div
              key={conv.id}
              className={`conversation-item ${conversationId === conv.id ? 'active' : ''}`}
              onClick={() => handleConversationClick(conv.id)}
            >
              <div className="conversation-title">{conv.title || '新对话'}</div>
              <div className="conversation-meta">
                {new Date(conv.updated_at).toLocaleString('zh-CN', {
                  month: 'short',
                  day: 'numeric',
                  hour: '2-digit',
                  minute: '2-digit',
                })}
              </div>
              <button
                className="delete-button"
                onClick={(e) => handleDeleteConversation(e, conv.id)}
              >
                ×
              </button>
            </div>
          ))
        )}
      </div>
    </div>
  );
}


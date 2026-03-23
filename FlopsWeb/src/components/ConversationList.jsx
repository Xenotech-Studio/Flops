import { useState, useEffect } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import './ConversationList.css';

const API_BASE = '/api';

export default function ConversationList({ onNewChat, onOpenConversationInfo }) {
  const navigate = useNavigate();
  const { conversationId } = useParams();
  const { token, getAuthHeaders } = useAuthContext();
  const [conversations, setConversations] = useState([]);
  /** 侧栏「进行中」：来自 GET /conversations 的 chat_v2_running + /conversations/inbox/stream SSE */
  const [chatV2RunningByConv, setChatV2RunningByConv] = useState({});
  /** chat_v2 刚结束未打开：列表对勾（打开会话 GET 后清除） */
  const [chatV2UnreadByConv, setChatV2UnreadByConv] = useState({});
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    if (!token) return;
    loadConversations();
    
    // 监听对话更新事件
    const handleUpdate = () => {
      // 回复结束等场景会频繁触发：后台刷新即可，避免清空列表造成闪烁
      loadConversations({ silent: true });
    };
    window.addEventListener('conversation-updated', handleUpdate);
    window.addEventListener('conversation-changed', handleUpdate);
    
    return () => {
      window.removeEventListener('conversation-updated', handleUpdate);
      window.removeEventListener('conversation-changed', handleUpdate);
    };
  }, [token]);

  // SSE 收件箱状态（Bearer 需 fetch+ReadableStream，不能用 EventSource）
  useEffect(() => {
    if (!token) return undefined;
    const ac = new AbortController();
    const readLoop = async () => {
      try {
        const res = await fetch(`${API_BASE}/conversations/inbox/stream`, {
          headers: getAuthHeaders(),
          signal: ac.signal,
        });
        if (!res.ok || !res.body) return;
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          let sep;
          while ((sep = buffer.indexOf('\n\n')) !== -1) {
            const frame = buffer.slice(0, sep);
            buffer = buffer.slice(sep + 2);
            const dataLine = frame.split('\n').find((l) => l.startsWith('data:'));
            if (!dataLine) continue;
            const raw = dataLine.slice(5).trim();
            if (!raw) continue;
            try {
              const msg = JSON.parse(raw);
              if (msg.type === 'inbox_snapshot' && msg.running && typeof msg.running === 'object') {
                setChatV2RunningByConv(
                  Object.fromEntries(Object.entries(msg.running).filter(([, v]) => v === true))
                );
              }
              if (msg.type === 'inbox_snapshot' && Object.prototype.hasOwnProperty.call(msg, 'unread') && msg.unread && typeof msg.unread === 'object') {
                setChatV2UnreadByConv(
                  Object.fromEntries(Object.entries(msg.unread).filter(([, v]) => v === true))
                );
              }
              if (msg.type === 'conversation_run' && msg.conversation_id != null) {
                const id = String(msg.conversation_id);
                setChatV2RunningByConv((prev) => {
                  const next = { ...prev };
                  if (msg.running) next[id] = true;
                  else delete next[id];
                  return next;
                });
              } else if (msg.type === 'conversation_unread' && msg.conversation_id != null) {
                const id = String(msg.conversation_id);
                setChatV2UnreadByConv((prev) => {
                  const next = { ...prev };
                  if (msg.unread) next[id] = true;
                  else delete next[id];
                  return next;
                });
              }
            } catch {
              /* ignore bad JSON */
            }
          }
        }
      } catch (e) {
        if (e?.name !== 'AbortError') {
          console.warn('inbox stream:', e);
        }
      }
    };
    readLoop();
    return () => ac.abort();
    // 仅用 token：getAuthHeaders 在 Provider 里每 render 新建，放入 deps 会导致反复断连
  }, [token]);

  const loadConversations = async (opts = {}) => {
    const silent = Boolean(opts.silent);
    try {
      if (!silent) setLoading(true);
      const response = await fetch(`${API_BASE}/conversations`, {
        headers: getAuthHeaders(),
      });
      if (response.ok) {
        const data = await response.json();
        setConversations(data);
        setChatV2RunningByConv((prev) => {
          const next = { ...prev };
          data.forEach((c) => {
            // 旧版 API 无 chat_v2_running 字段时不要清空（仍可由 SSE 维护）
            if (Object.prototype.hasOwnProperty.call(c, 'chat_v2_running')) {
              if (c.chat_v2_running) next[c.id] = true;
              else delete next[c.id];
            }
          });
          return next;
        });
        setChatV2UnreadByConv((prev) => {
          const next = { ...prev };
          data.forEach((c) => {
            if (Object.prototype.hasOwnProperty.call(c, 'chat_v2_unread')) {
              if (c.chat_v2_unread) next[c.id] = true;
              else delete next[c.id];
            }
          });
          return next;
        });
      }
    } catch (error) {
      console.error('加载对话列表失败:', error);
    } finally {
      if (!silent) setLoading(false);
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
        setChatV2RunningByConv((prev) => {
          const next = { ...prev };
          delete next[id];
          return next;
        });
        setChatV2UnreadByConv((prev) => {
          const next = { ...prev };
          delete next[id];
          return next;
        });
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
              <div className="conversation-item-title-row">
                <div
                  className={`conversation-title${onOpenConversationInfo ? ' conversation-title--action' : ''}`}
                  role={onOpenConversationInfo ? 'button' : undefined}
                  tabIndex={onOpenConversationInfo ? 0 : undefined}
                  title={onOpenConversationInfo ? '对话信息与记忆' : undefined}
                  onClick={
                    onOpenConversationInfo
                      ? (e) => {
                          e.stopPropagation();
                          onOpenConversationInfo(conv);
                        }
                      : undefined
                  }
                  onKeyDown={
                    onOpenConversationInfo
                      ? (e) => {
                          if (e.key === 'Enter' || e.key === ' ') {
                            e.preventDefault();
                            e.stopPropagation();
                            onOpenConversationInfo(conv);
                          }
                        }
                      : undefined
                  }
                >
                  {conv.title || '新对话'}
                </div>
                {chatV2RunningByConv[conv.id] ? (
                  <span className="inbox-run-spinner" title="生成中" aria-label="生成中" />
                ) : chatV2UnreadByConv[conv.id] ? (
                  <span className="inbox-unread-check" title="新回复" aria-label="新回复">
                    ✓
                  </span>
                ) : null}
              </div>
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


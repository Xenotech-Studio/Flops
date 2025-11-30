import { useState, useEffect, useRef, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import { useAuth } from '../contexts/AuthContext';
import './Admin.css';

const API_BASE = '/api';
const DEFAULT_COLUMN_WIDTH = 150;

export default function Admin() {
  const navigate = useNavigate();
  const { user, getAuthHeaders, logout } = useAuth();
  const [users, setUsers] = useState([]);
  const [conversations, setConversations] = useState([]);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState('users'); // 'users' or 'conversations'
  const [modalOpen, setModalOpen] = useState(false);
  const [modalContent, setModalContent] = useState('');
  
  // 列宽状态：{ 'users-0': 150, 'users-1': 150, ... }
  const [columnWidths, setColumnWidths] = useState({});
  const draggingRef = useRef({
    isDragging: false,
    tableType: null,
    columnIndex: null,
    startX: 0,
    startWidth: 0,
  });
  const saveTimeoutRef = useRef(null);

  // 保存列宽到服务器
  const saveColumnWidths = useCallback(async (widths) => {
    try {
      await fetch(`${API_BASE}/admin/column-widths`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(widths),
      });
    } catch (error) {
      console.error('保存列宽失败:', error);
    }
  }, [getAuthHeaders]);

  // 拖拽中
  const handleResizeMove = useCallback((e) => {
    if (!draggingRef.current.isDragging) return;

    const { startX, startWidth, tableType, columnIndex } = draggingRef.current;
    const diff = e.clientX - startX;
    const newWidth = Math.max(50, startWidth + diff); // 最小宽度50px

    const key = `${tableType}-${columnIndex}`;
    setColumnWidths((prev) => {
      const newWidths = {
        ...prev,
        [key]: newWidth,
      };

      // 清除之前的保存定时器
      if (saveTimeoutRef.current) {
        clearTimeout(saveTimeoutRef.current);
      }

      // 使用防抖，延迟500ms保存
      saveTimeoutRef.current = setTimeout(() => {
        saveColumnWidths(newWidths);
      }, 500);

      return newWidths;
    });
  }, [saveColumnWidths]);

  // 结束拖拽
  const handleResizeEnd = useCallback(() => {
    draggingRef.current.isDragging = false;
    document.removeEventListener('mousemove', handleResizeMove);
    document.removeEventListener('mouseup', handleResizeEnd);
    document.body.style.cursor = '';
    document.body.style.userSelect = '';

    // 清除之前的保存定时器
    if (saveTimeoutRef.current) {
      clearTimeout(saveTimeoutRef.current);
    }

    // 立即保存列宽
    setColumnWidths((prev) => {
      saveColumnWidths(prev);
      return prev;
    });
  }, [handleResizeMove, saveColumnWidths]);

  useEffect(() => {
    // 检查用户是否是 steven
    if (!user || user.id !== 'steven') {
      navigate('/');
      return;
    }

    const loadData = async () => {
      try {
        setLoading(true);
        const [usersResponse, conversationsResponse, columnWidthsResponse] = await Promise.all([
          fetch(`${API_BASE}/admin/users`, {
            headers: getAuthHeaders(),
          }),
          fetch(`${API_BASE}/admin/conversations`, {
            headers: getAuthHeaders(),
          }),
          fetch(`${API_BASE}/admin/column-widths`, {
            headers: getAuthHeaders(),
          }),
        ]);

        if (usersResponse.ok) {
          const usersData = await usersResponse.json();
          setUsers(usersData);
        }

        if (conversationsResponse.ok) {
          const conversationsData = await conversationsResponse.json();
          setConversations(conversationsData);
        }

        if (columnWidthsResponse.ok) {
          const columnWidthsData = await columnWidthsResponse.json();
          if (Object.keys(columnWidthsData).length > 0) {
            setColumnWidths(columnWidthsData);
          }
        }
      } catch (error) {
        console.error('加载数据失败:', error);
      } finally {
        setLoading(false);
      }
    };

    loadData();

    // 清理函数：组件卸载时移除事件监听器
    return () => {
      document.removeEventListener('mousemove', handleResizeMove);
      document.removeEventListener('mouseup', handleResizeEnd);
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      // 清理保存定时器
      if (saveTimeoutRef.current) {
        clearTimeout(saveTimeoutRef.current);
      }
    };
  }, [user, navigate, getAuthHeaders, handleResizeMove, handleResizeEnd]);

  const handleBackToHome = () => {
    navigate('/');
  };

  const formatDate = (dateString) => {
    return new Date(dateString).toLocaleString('zh-CN', {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  };

  const handleShowSource = (data) => {
    setModalContent(JSON.stringify(data, null, 2));
    setModalOpen(true);
  };

  const handleCloseModal = () => {
    setModalOpen(false);
    setModalContent('');
  };

  // 获取列宽
  const getColumnWidth = useCallback((tableType, columnIndex) => {
    const key = `${tableType}-${columnIndex}`;
    return columnWidths[key] || DEFAULT_COLUMN_WIDTH;
  }, [columnWidths]);

  // 开始拖拽
  const handleResizeStart = (e, tableType, columnIndex) => {
    e.preventDefault();
    e.stopPropagation();
    
    const startWidth = getColumnWidth(tableType, columnIndex);
    draggingRef.current = {
      isDragging: true,
      tableType,
      columnIndex,
      startX: e.clientX,
      startWidth,
    };

    document.addEventListener('mousemove', handleResizeMove);
    document.addEventListener('mouseup', handleResizeEnd);
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
  };

  // 用户列表列配置
  const userColumns = [
    { key: 'id', label: 'ID' },
    { key: 'nickname', label: '昵称' },
    { key: 'avatar', label: '头像' },
    { key: 'source', label: '源码' },
  ];

  // 对话列表列配置
  const conversationColumns = [
    { key: 'id', label: '对话ID' },
    { key: 'user_id', label: '用户ID' },
    { key: 'title', label: '标题' },
    { key: 'message_count', label: '消息数' },
    { key: 'created_at', label: '创建时间' },
    { key: 'updated_at', label: '更新时间' },
    { key: 'source', label: '源码' },
  ];

  return (
    <div className="admin-container">
      <div className="admin-header">
        <h1>管理员面板</h1>
        <div className="admin-header-actions">
          <span className="user-name">{user?.nickname || user?.id}</span>
          <button onClick={handleBackToHome} className="back-button">返回首页</button>
          <button onClick={logout} className="logout-button">退出</button>
        </div>
      </div>

      <div className="admin-tabs">
        <button
          className={`tab-button ${activeTab === 'users' ? 'active' : ''}`}
          onClick={() => setActiveTab('users')}
        >
          用户列表 ({users.length})
        </button>
        <button
          className={`tab-button ${activeTab === 'conversations' ? 'active' : ''}`}
          onClick={() => setActiveTab('conversations')}
        >
          对话列表 ({conversations.length})
        </button>
      </div>

      <div className="admin-content">
        {loading ? (
          <div className="loading">加载中...</div>
        ) : (
          <>
            {activeTab === 'users' && (
              <div className="flex-table-container">
                <div className="flex-table">
                  {/* 表头 */}
                  <div className="flex-table-header">
                    {userColumns.map((col, index) => (
                      <div
                        key={col.key}
                        className="flex-table-cell flex-table-header-cell"
                        style={{ width: `${getColumnWidth('users', index)}px`, minWidth: `${getColumnWidth('users', index)}px` }}
                      >
                        <span>{col.label}</span>
                        {index < userColumns.length - 1 && (
                          <div
                            className="resizer"
                            onMouseDown={(e) => handleResizeStart(e, 'users', index)}
                          />
                        )}
                      </div>
                    ))}
                  </div>
                  {/* 表体 */}
                  <div className="flex-table-body">
                    {users.length === 0 ? (
                      <div className="flex-table-row empty-row">
                        <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                          暂无用户
                        </div>
                      </div>
                    ) : (
                      users.map((u) => (
                        <div key={u.id} className="flex-table-row">
                          {userColumns.map((col, index) => (
                            <div
                              key={col.key}
                              className="flex-table-cell"
                              style={{ width: `${getColumnWidth('users', index)}px`, minWidth: `${getColumnWidth('users', index)}px` }}
                            >
                              {col.key === 'id' && u.id}
                              {col.key === 'nickname' && (u.nickname || '-')}
                              {col.key === 'avatar' && (
                                u.avatarUrl ? (
                                  <img src={u.avatarUrl} alt="avatar" className="avatar-img" />
                                ) : (
                                  '-'
                                )
                              )}
                              {col.key === 'source' && (
                                <button
                                  className="source-button"
                                  onClick={() => handleShowSource(u)}
                                  title="查看源码"
                                >
                                  {'</>'}
                                </button>
                              )}
                            </div>
                          ))}
                        </div>
                      ))
                    )}
                  </div>
                </div>
              </div>
            )}

            {activeTab === 'conversations' && (
              <div className="flex-table-container">
                <div className="flex-table">
                  {/* 表头 */}
                  <div className="flex-table-header">
                    {conversationColumns.map((col, index) => (
                      <div
                        key={col.key}
                        className="flex-table-cell flex-table-header-cell"
                        style={{ width: `${getColumnWidth('conversations', index)}px`, minWidth: `${getColumnWidth('conversations', index)}px` }}
                      >
                        <span>{col.label}</span>
                        {index < conversationColumns.length - 1 && (
                          <div
                            className="resizer"
                            onMouseDown={(e) => handleResizeStart(e, 'conversations', index)}
                          />
                        )}
                      </div>
                    ))}
                  </div>
                  {/* 表体 */}
                  <div className="flex-table-body">
                    {conversations.length === 0 ? (
                      <div className="flex-table-row empty-row">
                        <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                          暂无对话
                        </div>
                      </div>
                    ) : (
                      conversations.map((conv) => (
                        <div key={conv.id} className="flex-table-row">
                          {conversationColumns.map((col, index) => (
                            <div
                              key={col.key}
                              className="flex-table-cell"
                              style={{ width: `${getColumnWidth('conversations', index)}px`, minWidth: `${getColumnWidth('conversations', index)}px` }}
                            >
                              {col.key === 'id' && <span className="conversation-id">{conv.id}</span>}
                              {col.key === 'user_id' && conv.user_id}
                              {col.key === 'title' && (conv.title || '新对话')}
                              {col.key === 'message_count' && (conv.message_count || 0)}
                              {col.key === 'created_at' && formatDate(conv.created_at)}
                              {col.key === 'updated_at' && formatDate(conv.updated_at)}
                              {col.key === 'source' && (
                                <button
                                  className="source-button"
                                  onClick={() => handleShowSource(conv)}
                                  title="查看源码"
                                >
                                  {'</>'}
                                </button>
                              )}
                            </div>
                          ))}
                        </div>
                      ))
                    )}
                  </div>
                </div>
              </div>
            )}
          </>
        )}
      </div>

      {/* JSON 源码弹窗 */}
      {modalOpen && (
        <div className="modal-overlay" onClick={handleCloseModal}>
          <div className="modal-content" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>源码</h2>
              <button className="modal-close-button" onClick={handleCloseModal}>
                ×
              </button>
            </div>
            <div className="modal-body">
              <pre className="modal-json-content">{modalContent}</pre>
            </div>
            <div className="modal-footer">
              <button className="modal-copy-button" onClick={() => {
                navigator.clipboard.writeText(modalContent);
                alert('已复制到剪贴板');
              }}>
                复制
              </button>
              <button className="modal-close-button-footer" onClick={handleCloseModal}>
                关闭
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}


import { useState, useEffect, useRef, useCallback } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import './Admin.css';

const API_BASE = '/api';
const DEFAULT_COLUMN_WIDTH = 150;

export default function Admin() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { user, getAuthHeaders, logout } = useAuthContext();
  const [users, setUsers] = useState([]);
  const [conversations, setConversations] = useState([]);
  const [messages, setMessages] = useState([]);
  const [desktopReleases, setDesktopReleases] = useState([]);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState('users'); // 'users', 'conversations', 'messages', 'desktop'
  const [modalOpen, setModalOpen] = useState(false);
  const [modalContent, setModalContent] = useState('');
  
  // 筛选状态：{ 'users': { column: 'id', value: '' }, ... }
  const [filters, setFilters] = useState({
    users: { column: '', value: '' },
    conversations: { column: '', value: '' },
    messages: { column: '', value: '' },
    desktop: { column: '', value: '' },
  });
  // 筛选器展开状态
  const [filterExpanded, setFilterExpanded] = useState(false);
  
  // 多选状态：{ 'users': Set, 'conversations': Set, 'messages': Set }
  const [selectedItems, setSelectedItems] = useState({
    users: new Set(),
    conversations: new Set(),
    messages: new Set(),
  });
  
  // 删除进度状态
  const [deleteProgress, setDeleteProgress] = useState({
    show: false,
    current: 0,
    total: 0,
  });
  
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

  // 加载桌面端版本列表
  const loadDesktopReleases = useCallback(async () => {
    try {
      const res = await fetch(`${API_BASE}/admin/desktop-releases`, { headers: getAuthHeaders() });
      if (res.ok) {
        const data = await res.json();
        setDesktopReleases(Array.isArray(data) ? data : []);
      }
    } catch (e) {
      console.error('加载桌面端版本失败:', e);
    }
  }, [getAuthHeaders]);

  // 设置桌面端版本发布状态
  const setDesktopReleasePublished = useCallback(async (version, published) => {
    try {
      const res = await fetch(`${API_BASE}/admin/desktop-releases/${encodeURIComponent(version)}`, {
        method: 'PATCH',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ published }),
      });
      if (res.ok) await loadDesktopReleases();
    } catch (e) {
      console.error('设置发布状态失败:', e);
    }
  }, [getAuthHeaders, loadDesktopReleases]);

  // 从URL参数初始化
  useEffect(() => {
    const tab = searchParams.get('tab') || 'users';
    setActiveTab(tab);
    
    const filterColumn = searchParams.get('filter_column') || '';
    const filterValue = searchParams.get('filter_value') || '';
    
    if (filterColumn || filterValue) {
      setFilters((prev) => ({
        ...prev,
        [tab]: { column: filterColumn, value: filterValue },
      }));
      setFilterExpanded(true);
    } else {
      setFilterExpanded(false);
    }
  }, []); // 只在组件挂载时执行一次

  // 更新URL参数
  const updateSearchParams = useCallback((tab, filterColumn, filterValue) => {
    const params = new URLSearchParams();
    if (tab) params.set('tab', tab);
    if (filterColumn) params.set('filter_column', filterColumn);
    if (filterValue) params.set('filter_value', filterValue);
    setSearchParams(params);
  }, [setSearchParams]);

  // 加载数据的函数
  const loadData = useCallback(async (tab, filterColumn, filterValue) => {
    try {
      setLoading(true);
      const params = new URLSearchParams();
      if (filterColumn) params.set('filter_column', filterColumn);
      if (filterValue) params.set('filter_value', filterValue);
      const queryString = params.toString();
      const urlSuffix = queryString ? `?${queryString}` : '';

      const [usersResponse, conversationsResponse, messagesResponse, columnWidthsResponse] = await Promise.all([
        fetch(`${API_BASE}/admin/users${urlSuffix}`, {
          headers: getAuthHeaders(),
        }),
        fetch(`${API_BASE}/admin/conversations${urlSuffix}`, {
          headers: getAuthHeaders(),
        }),
        fetch(`${API_BASE}/admin/messages${urlSuffix}`, {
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

      if (messagesResponse.ok) {
        const messagesData = await messagesResponse.json();
        setMessages(messagesData);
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
  }, [getAuthHeaders]);

  useEffect(() => {
    // 检查用户是否是 steven
    if (!user || user.id !== 'steven') {
      navigate('/');
      return;
    }

    // 从URL参数获取筛选条件
    const tab = searchParams.get('tab') || 'users';
    const filterColumn = searchParams.get('filter_column') || '';
    const filterValue = searchParams.get('filter_value') || '';

    loadData(tab, filterColumn, filterValue);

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
  }, [user, navigate, getAuthHeaders, handleResizeMove, handleResizeEnd, loadData, searchParams]);

  // 当筛选条件或tab变化时重新加载数据
  useEffect(() => {
    if (!user || user.id !== 'steven') return;

    const currentFilter = filters[activeTab];
    const filterColumn = (currentFilter && currentFilter.column) || '';
    const filterValue = (currentFilter && currentFilter.value) || '';

    if (activeTab === 'desktop') {
      loadDesktopReleases();
    } else {
      loadData(activeTab, filterColumn, filterValue);
    }
    updateSearchParams(activeTab, filterColumn, filterValue);
  }, [activeTab, filters, user, loadDesktopReleases, loadData, updateSearchParams]);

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

  // 处理筛选变化
  const handleFilterChange = (tab, column, value) => {
    setFilters((prev) => ({
      ...prev,
      [tab]: { column, value },
    }));
    // 如果有筛选条件，自动展开
    if (column || value) {
      setFilterExpanded(true);
    }
  };

  // 切换筛选器展开/折叠
  const toggleFilter = () => {
    setFilterExpanded(!filterExpanded);
  };

  // 处理tab切换
  const handleTabChange = (tab) => {
    setActiveTab(tab);
    // 如果新tab没有筛选条件，折叠筛选器
    if (!filters[tab].column && !filters[tab].value) {
      setFilterExpanded(false);
    } else {
      setFilterExpanded(true);
    }
    // 清空选择
    setSelectedItems((prev) => ({
      ...prev,
      [tab]: new Set(),
    }));
    updateSearchParams(tab, filters[tab].column, filters[tab].value);
  };

  // 处理查看对话内容
  const handleViewConversationMessages = (conversationId) => {
    setActiveTab('messages');
    handleFilterChange('messages', 'conversation_id', conversationId);
    updateSearchParams('messages', 'conversation_id', conversationId);
  };

  // 处理单项选择
  const handleItemSelect = (tab, itemId, checked) => {
    setSelectedItems((prev) => {
      const newSet = new Set(prev[tab]);
      if (checked) {
        newSet.add(itemId);
      } else {
        newSet.delete(itemId);
      }
      return {
        ...prev,
        [tab]: newSet,
      };
    });
  };

  // 处理全选/取消全选
  const handleSelectAll = (tab, items, checked) => {
    setSelectedItems((prev) => {
      const newSet = checked ? new Set(items.map(item => item.id)) : new Set();
      return {
        ...prev,
        [tab]: newSet,
      };
    });
  };

  // 批量删除（仅对话表）
  const handleBatchDelete = async () => {
    if (activeTab !== 'conversations') return;
    
    const selectedIds = Array.from(selectedItems.conversations);
    if (selectedIds.length === 0) return;

    if (!confirm(`确定要删除选中的 ${selectedIds.length} 个对话吗？`)) return;

    // 如果超过一个，显示进度条
    const showProgress = selectedIds.length > 1;
    if (showProgress) {
      setDeleteProgress({
        show: true,
        current: 0,
        total: selectedIds.length,
      });
    }

    try {
      // 逐个删除
      for (let i = 0; i < selectedIds.length; i++) {
        const conversationId = selectedIds[i];
        try {
          const response = await fetch(`${API_BASE}/conversations/${conversationId}`, {
            method: 'DELETE',
            headers: getAuthHeaders(),
          });
          if (!response.ok) {
            console.error(`删除对话 ${conversationId} 失败`);
          }
        } catch (error) {
          console.error(`删除对话 ${conversationId} 时出错:`, error);
        }
        
        // 更新进度
        if (showProgress) {
          setDeleteProgress({
            show: true,
            current: i + 1,
            total: selectedIds.length,
          });
        }
      }

      // 清空选择
      setSelectedItems((prev) => ({
        ...prev,
        conversations: new Set(),
      }));

      // 隐藏进度条
      if (showProgress) {
        setDeleteProgress({
          show: false,
          current: 0,
          total: 0,
        });
      }

      // 重新加载数据
      const currentFilter = filters[activeTab];
      await loadData(activeTab, currentFilter.column, currentFilter.value);
    } catch (error) {
      console.error('批量删除失败:', error);
      // 出错时也隐藏进度条
      setDeleteProgress({
        show: false,
        current: 0,
        total: 0,
      });
    }
  };

  // 获取当前选中的数量
  const getSelectedCount = (tab) => {
    return selectedItems[tab].size;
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
    { key: 'checkbox', label: '' },
    { key: 'id', label: 'ID' },
    { key: 'nickname', label: '昵称' },
    { key: 'avatar', label: '头像' },
    { key: 'source', label: '源码' },
  ];

  // 对话列表列配置
  const conversationColumns = [
    { key: 'checkbox', label: '' },
    { key: 'id', label: '对话ID' },
    { key: 'user_id', label: '用户ID' },
    { key: 'title', label: '标题' },
    { key: 'message_count', label: '消息数' },
    { key: 'created_at', label: '创建时间' },
    { key: 'updated_at', label: '更新时间' },
    { key: 'source', label: '源码' },
    { key: 'view', label: '查看内容' },
  ];

  // 消息列表列配置
  const messageColumns = [
    { key: 'checkbox', label: '' },
    { key: 'id', label: '消息ID' },
    { key: 'conversation_id', label: '对话ID' },
    { key: 'user_id', label: '用户ID' },
    { key: 'index', label: '索引' },
    { key: 'role', label: '角色' },
    { key: 'content', label: '内容' },
    { key: 'source', label: '源码' },
  ];

  // 获取可筛选的列
  const getFilterableColumns = (tab) => {
    if (tab === 'users') {
      return [
        { value: 'id', label: 'ID' },
        { value: 'nickname', label: '昵称' },
      ];
    } else if (tab === 'conversations') {
      return [
        { value: 'id', label: '对话ID' },
        { value: 'user_id', label: '用户ID' },
        { value: 'title', label: '标题' },
      ];
    } else if (tab === 'messages') {
      return [
        { value: 'conversation_id', label: '对话ID' },
        { value: 'user_id', label: '用户ID' },
        { value: 'role', label: '角色' },
      ];
    }
    return [];
  };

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
          onClick={() => handleTabChange('users')}
        >
          用户列表 ({users.length})
        </button>
        <button
          className={`tab-button ${activeTab === 'conversations' ? 'active' : ''}`}
          onClick={() => handleTabChange('conversations')}
        >
          对话列表 ({conversations.length})
        </button>
        <button
          className={`tab-button ${activeTab === 'messages' ? 'active' : ''}`}
          onClick={() => handleTabChange('messages')}
        >
          消息列表 ({messages.length})
        </button>
        <button
          className={`tab-button ${activeTab === 'desktop' ? 'active' : ''}`}
          onClick={() => handleTabChange('desktop')}
        >
          桌面端版本 ({desktopReleases.length})
        </button>
      </div>

      {/* 筛选UI */}
      <div className="admin-filters">
        <div className="filter-row">
          {(!filterExpanded && !filters[activeTab].column && !filters[activeTab].value) ? (
            <button
              onClick={toggleFilter}
              className="filter-toggle-button"
            >
              筛选
            </button>
          ) : (
            <div className="filter-controls">
              <label>按列筛选：</label>
              <select
                value={filters[activeTab].column}
                onChange={(e) => handleFilterChange(activeTab, e.target.value, filters[activeTab].value)}
                className="filter-select"
              >
                <option value="">-- 选择列 --</option>
                {getFilterableColumns(activeTab).map((col) => (
                  <option key={col.value} value={col.value}>
                    {col.label}
                  </option>
                ))}
              </select>
              <label>等于：</label>
              <input
                type="text"
                value={filters[activeTab].value}
                onChange={(e) => handleFilterChange(activeTab, filters[activeTab].column, e.target.value)}
                placeholder="输入筛选值"
                className="filter-input"
                disabled={!filters[activeTab].column}
              />
              {filters[activeTab].column && filters[activeTab].value && (
                <button
                  onClick={() => {
                    handleFilterChange(activeTab, '', '');
                    setFilterExpanded(false);
                  }}
                  className="filter-clear-button"
                >
                  清除筛选
                </button>
              )}
              {(!filters[activeTab].column && !filters[activeTab].value) && (
                <button
                  onClick={toggleFilter}
                  className="filter-collapse-button"
                >
                  收起
                </button>
              )}
            </div>
          )}
          {/* 批量删除按钮 */}
          {getSelectedCount(activeTab) > 0 && (
            <button
              onClick={handleBatchDelete}
              disabled={activeTab !== 'conversations' || deleteProgress.show}
              className={`batch-delete-button ${activeTab !== 'conversations' ? 'disabled' : ''}`}
              title={activeTab !== 'conversations' ? '仅对话表支持批量删除' : `删除选中的 ${getSelectedCount(activeTab)} 项`}
            >
              批量删除 ({getSelectedCount(activeTab)})
            </button>
          )}
        </div>
        {/* 删除进度条 */}
        {deleteProgress.show && (
          <div className="delete-progress-container">
            <div className="delete-progress-info">
              <span>正在删除：{deleteProgress.current} / {deleteProgress.total}</span>
            </div>
            <div className="delete-progress-bar">
              <div
                className="delete-progress-fill"
                style={{ width: `${(deleteProgress.current / deleteProgress.total) * 100}%` }}
              />
            </div>
          </div>
        )}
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
                        {col.key === 'checkbox' ? (
                          <input
                            type="checkbox"
                            checked={users.length > 0 && users.every(u => selectedItems.users.has(u.id))}
                            onChange={(e) => handleSelectAll('users', users, e.target.checked)}
                            title="全选/取消全选"
                          />
                        ) : (
                          <span>{col.label}</span>
                        )}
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
                              {col.key === 'checkbox' && (
                                <input
                                  type="checkbox"
                                  checked={selectedItems.users.has(u.id)}
                                  onChange={(e) => handleItemSelect('users', u.id, e.target.checked)}
                                />
                              )}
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
                        {col.key === 'checkbox' ? (
                          <input
                            type="checkbox"
                            checked={conversations.length > 0 && conversations.every(conv => selectedItems.conversations.has(conv.id))}
                            onChange={(e) => handleSelectAll('conversations', conversations, e.target.checked)}
                            title="全选/取消全选"
                          />
                        ) : (
                          <span>{col.label}</span>
                        )}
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
                              {col.key === 'checkbox' && (
                                <input
                                  type="checkbox"
                                  checked={selectedItems.conversations.has(conv.id)}
                                  onChange={(e) => handleItemSelect('conversations', conv.id, e.target.checked)}
                                />
                              )}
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
                              {col.key === 'view' && (
                                <button
                                  className="view-button"
                                  onClick={() => handleViewConversationMessages(conv.id)}
                                  title="查看内容"
                                >
                                  查看内容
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

            {activeTab === 'desktop' && (
              <div className="admin-desktop-releases">
                <p className="admin-desktop-hint">
                  上传新版本请在本地 FlopsDesktop 目录执行 <code>yarn build:upload</code>（需配置 FLOPS_SERVER_URL 与 FLOPS_ACCESS_TOKEN）。发布后，客户端「检查更新」可见。
                </p>
                <div className="flex-table-container">
                  <div className="flex-table">
                    <div className="flex-table-header">
                      <div className="flex-table-cell flex-table-header-cell">版本</div>
                      <div className="flex-table-cell flex-table-header-cell">上传时间</div>
                      <div className="flex-table-cell flex-table-header-cell">状态</div>
                      <div className="flex-table-cell flex-table-header-cell">操作</div>
                    </div>
                    <div className="flex-table-body">
                      {desktopReleases.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>暂无桌面端版本</div>
                        </div>
                      ) : (
                        desktopReleases.map((r) => (
                          <div key={r.version} className="flex-table-row">
                            <div className="flex-table-cell">{r.version}</div>
                            <div className="flex-table-cell">{formatDate(r.uploaded_at || r.release_date)}</div>
                            <div className="flex-table-cell">{r.published ? '已发布' : '未发布'}</div>
                            <div className="flex-table-cell">
                              {r.published ? (
                                <button
                                  type="button"
                                  className="view-button"
                                  onClick={() => setDesktopReleasePublished(r.version, false)}
                                >
                                  取消发布
                                </button>
                              ) : (
                                <button
                                  type="button"
                                  className="source-button"
                                  onClick={() => setDesktopReleasePublished(r.version, true)}
                                >
                                  发布
                                </button>
                              )}
                            </div>
                          </div>
                        ))
                      )}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {activeTab === 'messages' && (
              <div className="flex-table-container">
                <div className="flex-table">
                  {/* 表头 */}
                  <div className="flex-table-header">
                    {messageColumns.map((col, index) => (
                      <div
                        key={col.key}
                        className="flex-table-cell flex-table-header-cell"
                        style={{ width: `${getColumnWidth('messages', index)}px`, minWidth: `${getColumnWidth('messages', index)}px` }}
                      >
                        {col.key === 'checkbox' ? (
                          <input
                            type="checkbox"
                            checked={messages.length > 0 && messages.every(msg => selectedItems.messages.has(msg.id))}
                            onChange={(e) => handleSelectAll('messages', messages, e.target.checked)}
                            title="全选/取消全选"
                          />
                        ) : (
                          <span>{col.label}</span>
                        )}
                        {index < messageColumns.length - 1 && (
                          <div
                            className="resizer"
                            onMouseDown={(e) => handleResizeStart(e, 'messages', index)}
                          />
                        )}
                      </div>
                    ))}
                  </div>
                  {/* 表体 */}
                  <div className="flex-table-body">
                    {messages.length === 0 ? (
                      <div className="flex-table-row empty-row">
                        <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                          暂无消息
                        </div>
                      </div>
                    ) : (
                      messages.map((msg) => (
                        <div key={msg.id} className="flex-table-row">
                          {messageColumns.map((col, index) => (
                            <div
                              key={col.key}
                              className="flex-table-cell"
                              style={{ width: `${getColumnWidth('messages', index)}px`, minWidth: `${getColumnWidth('messages', index)}px` }}
                            >
                              {col.key === 'checkbox' && (
                                <input
                                  type="checkbox"
                                  checked={selectedItems.messages.has(msg.id)}
                                  onChange={(e) => handleItemSelect('messages', msg.id, e.target.checked)}
                                />
                              )}
                              {col.key === 'id' && <span className="conversation-id">{msg.id}</span>}
                              {col.key === 'conversation_id' && <span className="conversation-id">{msg.conversation_id}</span>}
                              {col.key === 'user_id' && msg.user_id}
                              {col.key === 'index' && msg.index}
                              {col.key === 'role' && msg.role}
                              {col.key === 'content' && (
                                <span title={msg.content}>
                                  {msg.content ? (msg.content.length > 50 ? msg.content.substring(0, 50) + '...' : msg.content) : '-'}
                                </span>
                              )}
                              {col.key === 'source' && (
                                <button
                                  className="source-button"
                                  onClick={() => handleShowSource(msg)}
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


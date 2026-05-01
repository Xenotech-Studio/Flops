import { useState, useEffect, useMemo, useCallback, useRef } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useVirtualizer } from '@tanstack/react-virtual';
import { Archive, ArchiveRestore, X } from 'lucide-react';
import { useAuthContext } from '../userSystem/app/index.js';
import { getArchivedConversationIds, setArchivedConversationIds } from '../utils/conversationArchiveStorage.js';
import UsageHoverTooltip from '../flops-chat-ui/UsageHoverTooltip.jsx';
import './ConversationList.css';

const API_BASE = '/api';

/** 在新标签页打开对话（当前页不跳转）；路径与路由 /c/:id 一致 */
function openConversationInNewBrowserTab(conversationId) {
  const id = encodeURIComponent(String(conversationId ?? '').trim());
  if (!id) return;
  window.open(`/c/${id}`, '_blank', 'noopener,noreferrer');
}

/** 虚拟行粗略高度（含条目 margin），真实高度由 measureElement 修正 */
const CONVERSATION_ROW_ESTIMATE_PX = 58;

/** 侧栏操作图标：悬停一段时间后出现非原生 tooltip，避免误触 */
const CONVERSATION_ACTION_TOOLTIP_DELAY_MS = 450;

/** 与 ConversationList.css 中 @keyframes 名称一致 */
const ARCHIVE_OUT_ANIMATION_NAME = 'conversation-item-archive-out';
const UNARCHIVE_IN_ANIMATION_NAME = 'conversation-item-unarchive-in';

/** 滚动停止多久后允许虚拟行的 translateY 过渡（与 CSS --conv-list-row-y-duration 同量级） */
const LIST_SCROLL_LAYOUT_TRANSITION_IDLE_MS = 140;

export default function ConversationList({ onNewChat, onOpenConversationInfo, expandArchivedSignal }) {
  const navigate = useNavigate();
  const { conversationId } = useParams();
  const { token, getAuthHeaders } = useAuthContext();
  const [conversations, setConversations] = useState([]);
  /** 仅 Web 端 localStorage，被归档项不进入主列表 */
  const [archivedIds, setArchivedIds] = useState(() => getArchivedConversationIds());
  /** 主列表与「已归档」列表二选一全屏替换，避免长列表滚到底部 */
  const [listView, setListView] = useState('active');
  /** 侧栏「进行中」：来自 GET /conversations 的 chat_v2_running + /conversations/inbox/stream SSE */
  const [chatV2RunningByConv, setChatV2RunningByConv] = useState({});
  /** chat_v2 刚结束未打开：列表对勾（打开会话 GET 后清除） */
  const [chatV2UnreadByConv, setChatV2UnreadByConv] = useState({});
  const [loading, setLoading] = useState(true);
  const scrollParentRef = useRef(null);
  /** 正在播放「收进归档」动画的对话 id；真正写入 archivedIds 在动画结束后 */
  const [archivingOutId, setArchivingOutId] = useState(null);
  const archivingOutIdRef = useRef(null);
  /** 刚从归档恢复到主列表、待播放入场动画的对话 id（仅主列表渲染时生效） */
  const [unarchiveInIds, setUnarchiveInIds] = useState(() => new Set());
  const listScrollLayoutIdleTimerRef = useRef(null);

  const handleConversationListScroll = useCallback(() => {
    const el = scrollParentRef.current;
    if (!el) return;
    el.classList.add('conversation-list-content--scroll-driving');
    if (listScrollLayoutIdleTimerRef.current != null) {
      clearTimeout(listScrollLayoutIdleTimerRef.current);
    }
    listScrollLayoutIdleTimerRef.current = window.setTimeout(() => {
      listScrollLayoutIdleTimerRef.current = null;
      el.classList.remove('conversation-list-content--scroll-driving');
    }, LIST_SCROLL_LAYOUT_TRANSITION_IDLE_MS);
  }, []);

  useEffect(() => {
    return () => {
      if (listScrollLayoutIdleTimerRef.current != null) {
        clearTimeout(listScrollLayoutIdleTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (!token) return;
    loadConversations();

    const handleUpdate = () => {
      loadConversations({ silent: true });
    };
    window.addEventListener('conversation-updated', handleUpdate);
    window.addEventListener('conversation-changed', handleUpdate);

    return () => {
      window.removeEventListener('conversation-updated', handleUpdate);
      window.removeEventListener('conversation-changed', handleUpdate);
    };
  }, [token]);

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
  }, [token]);

  const persistArchived = useCallback((nextSet) => {
    setArchivedConversationIds(nextSet);
    setArchivedIds(nextSet);
  }, []);

  const commitArchiveId = useCallback((sid) => {
    setArchivedIds((prev) => {
      if (prev.has(sid)) return prev;
      const next = new Set(prev);
      next.add(sid);
      setArchivedConversationIds(next);
      return next;
    });
  }, []);

  const activeConversations = useMemo(
    () => conversations.filter((c) => !archivedIds.has(String(c.id))),
    [conversations, archivedIds]
  );

  const archivedConversations = useMemo(
    () => conversations.filter((c) => archivedIds.has(String(c.id))),
    [conversations, archivedIds]
  );

  const listRows = useMemo(
    () => (listView === 'archived' ? archivedConversations : activeConversations),
    [listView, archivedConversations, activeConversations]
  );

  const initialLoadBlocking = loading && conversations.length === 0;

  const virtualizer = useVirtualizer({
    count: initialLoadBlocking ? 0 : listRows.length,
    getScrollElement: () => scrollParentRef.current,
    estimateSize: () => CONVERSATION_ROW_ESTIMATE_PX,
    overscan: 12,
    getItemKey: (index) => {
      const row = listRows[index];
      return row ? `conv-${String(row.id)}` : `row-${index}`;
    },
  });

  /** 切换主列表 / 已归档时回到列表顶部，避免保留旧滚动位置 */
  useEffect(() => {
    scrollParentRef.current?.scrollTo({ top: 0, behavior: 'auto' });
  }, [listView]);

  useEffect(() => {
    if (expandArchivedSignal == null || expandArchivedSignal === 0) return;
    setListView('archived');
  }, [expandArchivedSignal]);

  useEffect(() => {
    return () => {
      const id = archivingOutIdRef.current;
      if (!id) return;
      const next = new Set(getArchivedConversationIds());
      next.add(id);
      setArchivedConversationIds(next);
    };
  }, []);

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

  const handleConversationClick = (e, id) => {
    if (e.metaKey || e.ctrlKey) {
      e.preventDefault();
      openConversationInNewBrowserTab(id);
      return;
    }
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
        persistArchived((() => {
          const next = new Set(archivedIds);
          next.delete(String(id));
          return next;
        })());
        setUnarchiveInIds((prev) => {
          const sid = String(id);
          if (!prev.has(sid)) return prev;
          const n = new Set(prev);
          n.delete(sid);
          return n;
        });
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

  const handleArchiveConversation = useCallback(
    (e, id) => {
      e.stopPropagation();
      const sid = String(id);
      if (archivingOutIdRef.current === sid) return;

      const activeBefore = conversations.filter((c) => !archivedIds.has(String(c.id)));
      const idx = activeBefore.findIndex((c) => String(c.id) === sid);
      let neighborId = null;
      if (idx >= 0) {
        if (idx < activeBefore.length - 1) neighborId = activeBefore[idx + 1].id;
        else if (idx > 0) neighborId = activeBefore[idx - 1].id;
      }

      const preferInstant =
        typeof window !== 'undefined' &&
        Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches);

      if (preferInstant) {
        persistArchived(new Set([...archivedIds, sid]));
        if (conversationId === sid) {
          if (neighborId != null) navigate(`/c/${neighborId}`);
          else navigate('/');
        }
        return;
      }

      const prevAnim = archivingOutIdRef.current;
      if (prevAnim && prevAnim !== sid) {
        commitArchiveId(prevAnim);
      }
      archivingOutIdRef.current = sid;
      setArchivingOutId(sid);

      if (conversationId === sid) {
        if (neighborId != null) navigate(`/c/${neighborId}`);
        else navigate('/');
      }
    },
    [archivedIds, commitArchiveId, conversationId, conversations, navigate, persistArchived]
  );

  const handleArchiveOutAnimationEnd = useCallback(
    (e, convId) => {
      if (e.target !== e.currentTarget) return;
      if (e.animationName !== ARCHIVE_OUT_ANIMATION_NAME) return;
      const sid = String(convId);
      if (archivingOutIdRef.current !== sid) return;
      archivingOutIdRef.current = null;
      setArchivingOutId(null);
      commitArchiveId(sid);
    },
    [commitArchiveId]
  );

  const handleUnarchiveConversation = useCallback(
    (e, id) => {
      e.stopPropagation();
      const sid = String(id);
      const next = new Set(archivedIds);
      next.delete(sid);
      persistArchived(next);

      const preferInstant =
        typeof window !== 'undefined' &&
        Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches);
      if (!preferInstant) {
        setUnarchiveInIds((prev) => {
          const n = new Set(prev);
          n.add(sid);
          return n;
        });
      }
    },
    [archivedIds, persistArchived]
  );

  const handleUnarchiveInAnimationEnd = useCallback((e, convId) => {
    if (e.target !== e.currentTarget) return;
    if (e.animationName !== UNARCHIVE_IN_ANIMATION_NAME) return;
    const sid = String(convId);
    setUnarchiveInIds((prev) => {
      if (!prev.has(sid)) return prev;
      const n = new Set(prev);
      n.delete(sid);
      return n;
    });
  }, []);

  const renderConversationRow = (conv, { archived, archivingOut, unarchiveIn } = {}) => (
    <div
      className={`conversation-item ${conversationId === conv.id ? 'active' : ''}${
        archived ? ' conversation-item--archived' : ''
      }${archivingOut ? ' conversation-item--archiving-out' : ''}${
        unarchiveIn ? ' conversation-item--unarchive-in' : ''
      }`}
      aria-busy={archivingOut ? true : undefined}
      onClick={(ev) =>
        !archivingOut && !unarchiveIn && handleConversationClick(ev, conv.id)
      }
      onAnimationEnd={(ev) => {
        if (archivingOut) handleArchiveOutAnimationEnd(ev, conv.id);
        else if (unarchiveIn) handleUnarchiveInAnimationEnd(ev, conv.id);
      }}
    >
      <div className="conversation-item-title-row">
        <div
          className={`conversation-title${
            onOpenConversationInfo && !archivingOut && !unarchiveIn ? ' conversation-title--action' : ''
          }`}
          role={onOpenConversationInfo && !archivingOut && !unarchiveIn ? 'button' : undefined}
          tabIndex={onOpenConversationInfo && !archivingOut && !unarchiveIn ? 0 : undefined}
          title={onOpenConversationInfo ? '对话信息与记忆' : undefined}
          onClick={
            onOpenConversationInfo && !archivingOut && !unarchiveIn
              ? (e) => {
                  if (e.metaKey || e.ctrlKey) {
                    e.preventDefault();
                    openConversationInNewBrowserTab(conv.id);
                    return;
                  }
                  e.stopPropagation();
                  onOpenConversationInfo(conv);
                }
              : undefined
          }
          onKeyDown={
            onOpenConversationInfo && !archivingOut && !unarchiveIn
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
      {archived ? (
        <span className="conversation-item-action-slot conversation-item-action-slot--unarchive">
          <UsageHoverTooltip
            content="取消归档"
            placement="below"
            align="end"
            showDelayMs={CONVERSATION_ACTION_TOOLTIP_DELAY_MS}
            className="conversation-item-action-tooltip-trigger"
            panelClassName="conversation-list-icon-tooltip-panel"
          >
            <button
              type="button"
              className="unarchive-button"
              aria-label="取消归档"
              onClick={(e) => handleUnarchiveConversation(e, conv.id)}
            >
              <ArchiveRestore size={15} strokeWidth={2} />
            </button>
          </UsageHoverTooltip>
        </span>
      ) : (
        <>
          <span className="conversation-item-action-slot conversation-item-action-slot--archive">
            <UsageHoverTooltip
              content="归档"
              placement="below"
              align="end"
              showDelayMs={CONVERSATION_ACTION_TOOLTIP_DELAY_MS}
              className="conversation-item-action-tooltip-trigger"
              panelClassName="conversation-list-icon-tooltip-panel"
            >
              <button
                type="button"
                className="archive-button"
                aria-label="归档"
                onClick={(e) => handleArchiveConversation(e, conv.id)}
              >
                <Archive size={15} strokeWidth={2} />
              </button>
            </UsageHoverTooltip>
          </span>
          <span className="conversation-item-action-slot conversation-item-action-slot--delete">
            <UsageHoverTooltip
              content="删除"
              placement="below"
              align="end"
              showDelayMs={CONVERSATION_ACTION_TOOLTIP_DELAY_MS}
              className="conversation-item-action-tooltip-trigger"
              panelClassName="conversation-list-icon-tooltip-panel"
            >
              <button
                type="button"
                className="delete-button"
                aria-label="删除对话"
                onClick={(e) => handleDeleteConversation(e, conv.id)}
              >
                <X size={15} strokeWidth={2} aria-hidden />
              </button>
            </UsageHoverTooltip>
          </span>
        </>
      )}
    </div>
  );

  let listBody = null;
  if (initialLoadBlocking) {
    listBody = <div className="loading">加载中...</div>;
  } else if (conversations.length === 0) {
    listBody = <div className="empty">还没有对话</div>;
  } else if (listRows.length === 0) {
    if (listView === 'archived') {
      listBody = <div className="empty">暂无已归档对话</div>;
    } else if (archivedConversations.length > 0) {
      listBody = <div className="empty">暂无未归档对话</div>;
    } else {
      listBody = <div className="empty">还没有对话</div>;
    }
  } else {
    const v = virtualizer;
    listBody = (
      <div
        className="conversation-list-virtual-outer"
        style={{
          position: 'relative',
          width: '100%',
          height: v.getTotalSize(),
        }}
      >
        {v.getVirtualItems().map((vi) => {
          const conv = listRows[vi.index];
          if (!conv) return null;
          const archived = listView === 'archived';
          const archivingOut = !archived && String(conv.id) === archivingOutId;
          const unarchiveIn = !archived && unarchiveInIds.has(String(conv.id));
          return (
            <div
              key={String(vi.key)}
              className={`conversation-list-virtual-row${
                archivingOut ? ' conversation-list-virtual-row--archiving-out' : ''
              }${unarchiveIn ? ' conversation-list-virtual-row--unarchive-in' : ''}`}
              data-index={vi.index}
              ref={v.measureElement}
              style={{
                position: 'absolute',
                top: 0,
                left: 0,
                width: '100%',
                transform: `translateY(${vi.start}px)`,
              }}
            >
              {renderConversationRow(conv, { archived, archivingOut, unarchiveIn })}
            </div>
          );
        })}
      </div>
    );
  }

  return (
    <div className="conversation-list">
      <div className="conversation-list-header">
        <button className="new-chat-button" onClick={onNewChat}>
          + 新对话
        </button>
      </div>
      <div
        ref={scrollParentRef}
        className="conversation-list-content"
        onScroll={handleConversationListScroll}
      >
        {listView === 'archived' ? (
          <div className="conversation-list-archived-bar" role="toolbar" aria-label="已归档">
            <div className="conversation-list-archived-bar-main">
              已归档：
              <Archive
                className="conversation-list-archived-bar-inline-icon"
                size={14}
                strokeWidth={2}
                aria-hidden
              />
              <span className="conversation-list-archived-bar-suffix">{archivedConversations.length}</span>
            </div>
            <button
              type="button"
              className="conversation-list-archived-bar-close"
              onClick={() => setListView('active')}
              aria-label="关闭已归档列表"
            >
              <X size={16} strokeWidth={2} aria-hidden />
            </button>
          </div>
        ) : null}
        {listBody}
      </div>
    </div>
  );
}

import { reduceBackgroundTasks } from '../flops-chat-ui/backgroundTasks.js';
import { useState, useEffect, useMemo, useCallback, useRef } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import { useVirtualizer } from '@tanstack/react-virtual';
import { Archive, ArchiveRestore, ChevronRight, Folder, FolderPlus, GitBranch, Mail, Pencil, Plus, Trash2, X } from 'lucide-react';
import { useAuthContext } from '../userSystem/app/index.js';
import {
  decryptConvListTitles,
  notifyKConvCacheUpdated,
  KCONV_CACHE_UPDATED_EVENT,
} from '../utils/convTitleDecrypt.js';
import {
  CONVERSATION_ACCESS_REQUEST_EVENT,
  CONVERSATION_TITLES_REQUEST_EVENT,
  SUBAGENT_CHILD_SPAWNED_EVENT,
} from '../utils/subagentAccessEvents.js';
import { autoMintPreMintChildren, base64ToBytes } from '../flops-chat-ui';
import {
  readSidebarSnapshot,
  writeSidebarConversations,
  writeSidebarProjects,
  writeSidebarFoldersByProject,
  conversationListFingerprint,
  projectListFingerprint,
  foldersByProjectFingerprint,
} from '../utils/sidebarSnapshotCache.js';
import {
  getFlopsClientInstanceId,
  withClientInstanceHeader,
} from '../utils/clientInstance.js';
import {
  isConversationDeleting,
  markConversationDeletingInList,
  parseDeleteConversationError,
} from './conversationDeletionState.js';
import {
  getExpandedFlowtaskProjectIds,
  setExpandedFlowtaskProjectIds,
  getProjectArchivedExpandedIds,
  setProjectArchivedExpandedIds,
  getGlobalArchivedSectionExpanded,
  setGlobalArchivedSectionExpanded,
  getExpandedFlowtaskFolderIds,
  setExpandedFlowtaskFolderIds,
} from '../utils/flowtaskSidebarStorage.js';
import UsageHoverTooltip from '../flops-chat-ui/UsageHoverTooltip.jsx';
import FlowtaskCreateProjectModal from './FlowtaskCreateProjectModal.jsx';
import FlowtaskCreateFolderModal from './FlowtaskCreateFolderModal.jsx';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import {
  mergeAwaitingUserFromList,
  reduceAwaitingUserFromEvent,
  removeConversationFromAwaitingUser,
  resolveConversationRowStatus,
} from '../utils/awaitingUserState.js';
import { formatUserDateTime, userInstantEpoch } from '../utils/userTime.js';
import { filterAndSortArchivedByUpdatedAtDesc } from '../utils/conversationTimeSort.js';
import { buildSidebarRows } from './sidebarRowsModel.js';
import './ConversationList.css';

const API_BASE = '/api';

function buildWebArchiveAccountKey({ authenticated, userId }) {
  if (!authenticated) return '';
  const uid = userId != null ? String(userId).trim() : '';
  if (!uid) return '';
  const origin =
    typeof window !== 'undefined' && window.location?.origin
      ? window.location.origin
      : '';
  return `${origin}|${API_BASE}|${uid}`;
}
const EMPTY_ARCHIVED_IDS = new Set();
const EMPTY_ARRAY = [];
const EMPTY_OBJECT = {};
const ARCHIVE_OUT_FALLBACK_MS = 480;

/** 在新标签页打开对话（当前页不跳转）；路径与路由 /c/:id 一致 */
function openConversationInNewBrowserTab(conversationId) {
  const id = encodeURIComponent(String(conversationId ?? '').trim());
  if (!id) return;
  window.open(`/c/${id}`, '_blank', 'noopener,noreferrer');
}

/** 在新标签页打开「新对话」预创建落地页；路径与首页 / 一致 */
function openNewChatInNewBrowserTab() {
  window.open('/', '_blank', 'noopener,noreferrer');
}

/** 异构虚拟行的粗略高度估算（measureElement 会矫正）*/
const ROW_ESTIMATE_PX = {
  conversation: 52,
  'section-header': 30,
  'project-row': 38,
  'folder-row': 32,
  'project-archived-toggle': 24,
  'global-archived-toggle': 32,
  'empty-hint': 36,
};

/** 侧栏操作图标：悬停一段时间后出现非原生 tooltip，避免误触 */
const CONVERSATION_ACTION_TOOLTIP_DELAY_MS = 450;

/** 与 ConversationList.css 中 @keyframes 名称一致 */
const ARCHIVE_OUT_ANIMATION_NAME = 'conversation-item-archive-out';
const UNARCHIVE_IN_ANIMATION_NAME = 'conversation-item-unarchive-in';

/** 滚动停止多久后允许虚拟行的 translateY 过渡（与 CSS --conv-list-row-y-duration 同量级） */
const LIST_SCROLL_LAYOUT_TRANSITION_IDLE_MS = 140;

function estimateRowSize(row) {
  if (!row) return ROW_ESTIMATE_PX.conversation;
  return ROW_ESTIMATE_PX[row.type] ?? ROW_ESTIMATE_PX.conversation;
}

export default function ConversationList({
  onNewChat,
  onOpenConversationInfo,
  onContinueConversation,
  onMarkConversationUnread,
  onClearActiveUnread,
  onConversationUnreadEvent,
  onInboxUnreadSnapshot,
  onActiveConversationInboxState,
  expandArchivedRequest = null,
  onConsumeExpandArchivedRequest,
  activeFlowtaskProjectId,
  activeConversationId,
  onConversationRun,
  onConversationHistoryChanged,
  onBackgroundTasks,
  archivedIds = EMPTY_ARCHIVED_IDS,
  syncedArchivedIds,
  legacyPendingIds = EMPTY_ARCHIVED_IDS,
  unconfirmedArchiveIds = EMPTY_ARCHIVED_IDS,
  archiveSupported = false,
  canArchive: canArchiveProp,
  canOpenArchivedView: canOpenArchivedViewProp,
  archiveError = '',
  onClearArchiveError,
  onSetConversationArchived,
  onSyncLegacyArchive,
  onDismissLegacyArchive,
  onSyncAllLegacyArchives,
  onDismissAllLegacyArchives,
  onArchiveFrame,
  onRefreshArchives,
  onCheckUnknownArchiveOp,
  onDismissUnknownArchiveOp,
  onConversationDeleted,
  onOwnedConversationIdsChange,
}) {
  const navigate = useNavigate();
  // 由 Chat 透传：进入 /settings/* 时也保持稳定，避免侧栏 active 高亮闪一下、
  // 依赖会话 id 的 effect 误以为切了会话。
  const conversationId = activeConversationId;
  const activeConversationIdRef = useRef(conversationId);
  activeConversationIdRef.current = conversationId;
  // 用 ref 持有，避免回调身份变化导致 inbox SSE effect 重订阅
  const onConversationRunRef = useRef(onConversationRun);
  onConversationRunRef.current = onConversationRun;
  const onConversationHistoryChangedRef = useRef(onConversationHistoryChanged);
  onConversationHistoryChangedRef.current = onConversationHistoryChanged;
  const onConversationUnreadEventRef = useRef(onConversationUnreadEvent);
  onConversationUnreadEventRef.current = onConversationUnreadEvent;
  const onInboxUnreadSnapshotRef = useRef(onInboxUnreadSnapshot);
  onInboxUnreadSnapshotRef.current = onInboxUnreadSnapshot;
  const onActiveConversationInboxStateRef = useRef(onActiveConversationInboxState);
  onActiveConversationInboxStateRef.current = onActiveConversationInboxState;
  const onArchiveFrameRef = useRef(onArchiveFrame);
  onArchiveFrameRef.current = onArchiveFrame;
  const onRefreshArchivesRef = useRef(onRefreshArchives);
  onRefreshArchivesRef.current = onRefreshArchives;
  const onCheckUnknownArchiveOpRef = useRef(onCheckUnknownArchiveOp);
  onCheckUnknownArchiveOpRef.current = onCheckUnknownArchiveOp;
  const onDismissUnknownArchiveOpRef = useRef(onDismissUnknownArchiveOp);
  onDismissUnknownArchiveOpRef.current = onDismissUnknownArchiveOp;
  const onConversationDeletedRef = useRef(onConversationDeleted);
  onConversationDeletedRef.current = onConversationDeleted;
  const onOwnedConversationIdsChangeRef = useRef(onOwnedConversationIdsChange);
  onOwnedConversationIdsChangeRef.current = onOwnedConversationIdsChange;
  const onConsumeExpandArchivedRequestRef = useRef(onConsumeExpandArchivedRequest);
  onConsumeExpandArchivedRequestRef.current = onConsumeExpandArchivedRequest;
  const lastConsumedExpandIdRef = useRef(0);
  const { authenticated, getAuthHeaders, user } = useAuthContext();
  const { timeZone } = useDisplaySettings();
  const userIdForCache = authenticated && user?.id ? String(user.id) : null;
  const accountKey = buildWebArchiveAccountKey({ authenticated, userId: user?.id });
  const activeAccountKeyRef = useRef(accountKey);
  activeAccountKeyRef.current = accountKey;
  const loadConversationsAcRef = useRef(null);
  const loadConversationsSeqRef = useRef(0);
  const inboxConnectionSeqRef = useRef(0);
  const canArchive = canArchiveProp !== undefined ? Boolean(canArchiveProp) : Boolean(archiveSupported);
  const canOpenArchivedView =
    canOpenArchivedViewProp !== undefined
      ? Boolean(canOpenArchivedViewProp)
      : Boolean(canArchive || (archivedIds && archivedIds.size > 0));
  /**
   * SWR seed：上次拉到的 conversations / projects / foldersByProject 在 localStorage 里有一份镜像，
   * 挂载时立刻拿来渲染，本轮 fetch 回来后再按内容指纹决定是否真 setState。
   * conversations 列表中的 title 仍是 ciphertext，需要走 decryptConvListTitles 才能展示中文标题。
   */
  const initialSidebarSnapshot = useMemo(
    () => (userIdForCache ? readSidebarSnapshot(userIdForCache) : null),
    [userIdForCache],
  );
  const initialSeedConversations = useMemo(() => {
    const cached = initialSidebarSnapshot?.conversations;
    if (!Array.isArray(cached) || cached.length === 0) return EMPTY_ARRAY;
    return decryptConvListTitles(cached);
  }, [initialSidebarSnapshot]);
  const initialSeedProjects = useMemo(() => {
    const cached = initialSidebarSnapshot?.projects;
    return Array.isArray(cached) ? cached : EMPTY_ARRAY;
  }, [initialSidebarSnapshot]);
  const initialSeedFolders = useMemo(() => {
    const cached = initialSidebarSnapshot?.foldersByProject;
    return cached && typeof cached === 'object' ? cached : EMPTY_OBJECT;
  }, [initialSidebarSnapshot]);

  const [conversationsBucket, setConversationsBucket] = useState(() => ({
    accountKey,
    value: initialSeedConversations,
  }));
  const conversations = useMemo(
    () => (conversationsBucket.accountKey === accountKey ? conversationsBucket.value : initialSeedConversations),
    [conversationsBucket, accountKey, initialSeedConversations],
  );
  const setConversations = useCallback((updater, targetKey = activeAccountKeyRef.current) => {
    setConversationsBucket((prev) => {
      const base = prev.accountKey === targetKey ? prev.value : [];
      const next = typeof updater === 'function' ? updater(base) : updater;
      return { accountKey: targetKey, value: next };
    });
  }, []);
  const conversationsFingerprintRef = useRef({
    accountKey,
    fp: conversationListFingerprint(initialSidebarSnapshot?.conversations || []),
  });
  /**
   * 服务端原始列表（密文形态）。加密子对话的钥匙是在别处（打开父对话时）才拿到的，
   * 到时候要拿这份原始数据重跑一遍解密 —— state 里那份 title 已经被换成明文/哨兵了，
   * 不能拿它当输入。
   */
  const conversationsRawRef = useRef({
    accountKey,
    raw: initialSidebarSnapshot?.conversations || [],
  });
  /**
   * 主侧栏 vs 「仅已归档」筛选（账户菜单入口）：二选一全表替换，不滚到底部展开折叠区。
   * @type {'active' | 'archived'}
   */
  const [listViewState, setListViewState] = useState(() => ({ accountKey, view: 'active' }));
  const listView = listViewState.accountKey === accountKey ? listViewState.view : 'active';
  const [legacySyncAllConfirmState, setLegacySyncAllConfirmState] = useState({ accountKey: '', open: false });
  const legacySyncAllConfirmOpen =
    listView === 'archived' &&
    legacySyncAllConfirmState.accountKey === accountKey &&
    legacySyncAllConfirmState.open;
  const setListView = useCallback((nextView) => {
    const key = activeAccountKeyRef.current;
    setListViewState((prev) => {
      const cur = prev.accountKey === key ? prev.view : 'active';
      const resolved = typeof nextView === 'function' ? nextView(cur) : nextView;
      return { accountKey: key, view: resolved };
    });
    setLegacySyncAllConfirmState({ accountKey: key, open: false });
  }, []);
  /** 侧栏「进行中」：来自 GET /conversations 的 chat_v2_running + /conversations/inbox/stream SSE */
  const [runningBucket, setRunningBucket] = useState(() => ({ accountKey, value: EMPTY_OBJECT }));
  const chatV2RunningByConv = runningBucket.accountKey === accountKey ? runningBucket.value : EMPTY_OBJECT;
  const setChatV2RunningByConv = useCallback((updater, targetKey = activeAccountKeyRef.current) => {
    setRunningBucket((prev) => {
      const base = prev.accountKey === targetKey ? prev.value : {};
      const next = typeof updater === 'function' ? updater(base) : updater;
      return { accountKey: targetKey, value: next };
    });
  }, []);
  /** chat_v2 刚结束未打开：列表对勾（打开会话 GET 后清除） */
  const [unreadBucket, setUnreadBucket] = useState(() => ({ accountKey, value: EMPTY_OBJECT }));
  const chatV2UnreadByConv = unreadBucket.accountKey === accountKey ? unreadBucket.value : EMPTY_OBJECT;
  const setChatV2UnreadByConv = useCallback((updater, targetKey = activeAccountKeyRef.current) => {
    setUnreadBucket((prev) => {
      const base = prev.accountKey === targetKey ? prev.value : {};
      const next = typeof updater === 'function' ? updater(base) : updater;
      return { accountKey: targetKey, value: next };
    });
  }, []);
  /** 等待用户结构化回应（高风险确认 / 选择题 / 批量标题授权 / 对话访问授权）：列表单槽最高优先级 */
  const [awaitingBucket, setAwaitingBucket] = useState(() => ({ accountKey, value: EMPTY_OBJECT }));
  const chatV2AwaitingByConv = awaitingBucket.accountKey === accountKey ? awaitingBucket.value : EMPTY_OBJECT;
  const setChatV2AwaitingByConv = useCallback((updater, targetKey = activeAccountKeyRef.current) => {
    setAwaitingBucket((prev) => {
      const base = prev.accountKey === targetKey ? prev.value : {};
      const next = typeof updater === 'function' ? updater(base) : updater;
      return { accountKey: targetKey, value: next };
    });
  }, []);
  /** 侧栏对话项右键菜单：{ conv, archived, x, y } | null */
  const [rowContextMenu, setRowContextMenu] = useState(null);
  const rowContextMenuRef = useRef(null);

  useEffect(() => {
    if (!onOwnedConversationIdsChangeRef.current) return;
    if (!accountKey) {
      onOwnedConversationIdsChangeRef.current('', new Set());
      return;
    }
    const ids = new Set();
    for (let i = 0; i < conversations.length; i += 1) {
      const cid = String(conversations[i]?.id ?? '').trim();
      if (cid) ids.add(cid);
    }
    onOwnedConversationIdsChangeRef.current(accountKey, ids);
  }, [accountKey, conversations]);

  useEffect(() => {
    const id = String(conversationId || '').trim();
    onActiveConversationInboxStateRef.current?.({
      conversationId: id,
      unread: Boolean(id && chatV2UnreadByConv[id]),
      running: Boolean(id && chatV2RunningByConv[id]),
    });
  }, [conversationId, chatV2UnreadByConv, chatV2RunningByConv]);

  useEffect(() => {
    const onOptimisticUnread = (ev) => {
      const id = String(ev?.detail?.conversationId || '').trim();
      if (!id) return;
      const unread = Boolean(ev?.detail?.unread);
      setChatV2UnreadByConv((prev) => {
        if (unread) {
          if (prev[id] === true) return prev;
          return { ...prev, [id]: true };
        }
        if (!(id in prev)) return prev;
        const next = { ...prev };
        delete next[id];
        return next;
      });
    };
    window.addEventListener('flops-manual-unread-optimistic', onOptimisticUnread);
    return () => window.removeEventListener('flops-manual-unread-optimistic', onOptimisticUnread);
  }, []);

  useEffect(() => {
    if (!rowContextMenu) return undefined;
    const onPointerDown = (e) => {
      if (rowContextMenuRef.current?.contains(e.target)) return;
      setRowContextMenu(null);
    };
    const onKeyDown = (e) => {
      if (e.key === 'Escape') setRowContextMenu(null);
    };
    const onScrollOrResize = () => setRowContextMenu(null);
    document.addEventListener('mousedown', onPointerDown, true);
    document.addEventListener('keydown', onKeyDown);
    window.addEventListener('resize', onScrollOrResize);
    window.addEventListener('scroll', onScrollOrResize, true);
    return () => {
      document.removeEventListener('mousedown', onPointerDown, true);
      document.removeEventListener('keydown', onKeyDown);
      window.removeEventListener('resize', onScrollOrResize);
      window.removeEventListener('scroll', onScrollOrResize, true);
    };
  }, [rowContextMenu]);
  /**
   * 各会话「运行中的后台任务」集合：`{ [cid]: { [taskId]: true } }`。
   *
   * 与 chatV2RunningByConv 是**两条独立的数据源**：那个是「agent 在跑」（GET /conversations 的
   * chat_v2_running + conversation_run 事件），这份是「agent 没跑但后台任务还在跑」——只有 inbox
   * SSE 有（inbox_snapshot.tasks 种子 + task_status 增量），会话列表接口的行投影里根本没有对应字段，
   * 所以刷新列表既补不出它、也绝不能清它。行渲染时两者取或（与 FlopsDesktop 的 tab ⏳ 判定一致）。
   *
   * 存 task_id 集合而不是布尔：一个会话可能同时跑多个后台任务，粗粒度布尔会在其中一个结束时
   * 把整条会话的转圈误灭。
   */
  const [bgTaskBucket, setBgTaskBucket] = useState(() => ({ accountKey, value: EMPTY_OBJECT }));
  const bgTaskIdsByConv = bgTaskBucket.accountKey === accountKey ? bgTaskBucket.value : EMPTY_OBJECT;
  const setBgTaskIdsByConv = useCallback((updater, targetKey = activeAccountKeyRef.current) => {
    setBgTaskBucket((prev) => {
      const base = prev.accountKey === targetKey ? prev.value : {};
      const next = typeof updater === 'function' ? updater(base) : updater;
      return { accountKey: targetKey, value: next };
    });
  }, []);
  useEffect(() => { onBackgroundTasks?.(bgTaskIdsByConv); }, [bgTaskIdsByConv, onBackgroundTasks]);
  /**
   * 有 cache seed 时立刻渲染，不进 spinner；后台 fetch 仍走，回填同前。
   * 没 seed 时走老路径（loading=true 直到第一份 fetch 回来）。
   */
  const [loadingBucket, setLoadingBucket] = useState(() => ({
    accountKey,
    value: initialSeedConversations.length === 0,
  }));
  const loading = loadingBucket.accountKey === accountKey
    ? loadingBucket.value
    : initialSeedConversations.length === 0;
  const setLoading = useCallback((val, targetKey = activeAccountKeyRef.current) => {
    setLoadingBucket({ accountKey: targetKey, value: Boolean(val) });
  }, []);
  const scrollParentRef = useRef(null);
  /** 正在播放「收进归档」动画的对话 id；动画期间暂留活跃列表展示淡出，服务端 PUT 已立即发出 */
  const [archivingOutId, setArchivingOutId] = useState(null);
  const archivingOutIdRef = useRef(null);
  const archivingOutTimerRef = useRef(null);
  /** 刚从归档恢复到列表、待播放入场动画的对话 id */
  const [unarchiveInIds, setUnarchiveInIds] = useState(() => new Set());
  const listScrollLayoutIdleTimerRef = useRef(null);
  const fetchedMissingArchiveIdsRef = useRef(new Set());

  /** FlowTask 项目（来自 GET /api/flowtask/projects，含个人项目） */
  const [projectsBucket, setProjectsBucket] = useState(() => ({
    accountKey,
    value: initialSeedProjects,
  }));
  const projects = useMemo(
    () => (projectsBucket.accountKey === accountKey ? projectsBucket.value : initialSeedProjects),
    [projectsBucket, accountKey, initialSeedProjects],
  );
  const setProjects = useCallback((updater, targetKey = activeAccountKeyRef.current) => {
    setProjectsBucket((prev) => {
      const base = prev.accountKey === targetKey ? prev.value : [];
      const next = typeof updater === 'function' ? updater(base) : updater;
      return { accountKey: targetKey, value: next };
    });
  }, []);
  const projectsFingerprintRef = useRef({
    accountKey,
    fp: projectListFingerprint(initialSidebarSnapshot?.projects || []),
  });
  const [, setProjectsLoading] = useState(false);
  const [projectsError, setProjectsError] = useState(null);

  /** 展开状态（持久化） */
  const [expandedProjectIds, setExpandedProjectIdsState] = useState(() => getExpandedFlowtaskProjectIds());
  const [projectArchivedExpandedIds, setProjectArchivedExpandedIdsState] = useState(() =>
    getProjectArchivedExpandedIds(),
  );
  const [globalArchivedExpanded, setGlobalArchivedExpandedState] = useState(() =>
    getGlobalArchivedSectionExpanded(),
  );
  const [expandedFolderIds, setExpandedFolderIdsState] = useState(() => getExpandedFlowtaskFolderIds());

  /** Flops 项目内子文件夹（按 project_id 索引） */
  const [foldersBucket, setFoldersBucket] = useState(() => ({
    accountKey,
    value: initialSeedFolders,
  }));
  const foldersByProject = useMemo(
    () => (foldersBucket.accountKey === accountKey ? foldersBucket.value : initialSeedFolders),
    [foldersBucket, accountKey, initialSeedFolders],
  );
  const setFoldersByProject = useCallback((updater, targetKey = activeAccountKeyRef.current) => {
    setFoldersBucket((prev) => {
      const base = prev.accountKey === targetKey ? prev.value : {};
      const next = typeof updater === 'function' ? updater(base) : updater;
      return { accountKey: targetKey, value: next };
    });
  }, []);
  const foldersFingerprintRef = useRef({
    accountKey,
    fp: foldersByProjectFingerprint(initialSidebarSnapshot?.foldersByProject || {}),
  });

  /** 新建项目弹窗 */
  const [createProjectDialogOpen, setCreateProjectDialogOpen] = useState(false);
  /** 新建文件夹弹窗：targetProject 为 null 时关闭 */
  const [createFolderTarget, setCreateFolderTarget] = useState(null);
  /** 当前正在内联重命名的 folderId（null 表示无） */
  const [renamingFolderId, setRenamingFolderId] = useState(null);
  /** 重命名输入框临时值 */
  const [renamingFolderDraft, setRenamingFolderDraft] = useState('');

  /**
   * 拖拽：dropTarget 标识当前 drop target（仅用于视觉高亮）
   *   - 'recent'   = 「近期对话」分区
   *   - 'project:<pid>' = 某个项目行
   *   - null       = 无目标
   *
   * dragSourceConvIdRef 记录正在拖拽的 conv id；从 dataTransfer 读不到时用作回退。
   */
  const [dropTarget, setDropTarget] = useState(null);
  const dragSourceConvIdRef = useRef(null);
  /** 文件夹拖拽重排：源 { fid, pid } */
  const dragSourceFolderRef = useRef(null);
  /** 文件夹插入位置指示线：{ pid, beforeFid } —— beforeFid=null 表示插到末尾 */
  const [folderDropIndicator, setFolderDropIndicator] = useState(null);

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
    if (!authenticated || !accountKey) {
      try { loadConversationsAcRef.current?.abort(); } catch { /* ignore */ }
      loadConversationsAcRef.current = null;
      return undefined;
    }
    conversationsRawRef.current = {
      accountKey,
      raw: initialSidebarSnapshot?.conversations || [],
    };
    conversationsFingerprintRef.current = {
      accountKey,
      fp: conversationListFingerprint(initialSidebarSnapshot?.conversations || []),
    };
    loadConversations({ silent: initialSeedConversations.length > 0 });

    const handleUpdate = () => {
      loadConversations({ silent: true });
    };
    window.addEventListener('conversation-updated', handleUpdate);
    window.addEventListener('conversation-changed', handleUpdate);

    return () => {
      try { loadConversationsAcRef.current?.abort(); } catch { /* ignore */ }
      loadConversationsAcRef.current = null;
      window.removeEventListener('conversation-updated', handleUpdate);
      window.removeEventListener('conversation-changed', handleUpdate);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authenticated, accountKey]);

  /** 加载 FlowTask 项目；监听 flowtask-projects-changed 事件触发刷新 */
  useEffect(() => {
    if (!authenticated || !accountKey) return undefined;
    const capturedKey = accountKey;
    const capturedUserId = userIdForCache;
    let cancelled = false;
    let activeAc = null;
    projectsFingerprintRef.current = {
      accountKey: capturedKey,
      fp: projectListFingerprint(initialSidebarSnapshot?.projects || []),
    };
    const load = async () => {
      try { activeAc?.abort(); } catch { /* ignore */ }
      const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
      activeAc = ac;
      try {
        setProjectsLoading(true);
        setProjectsError(null);
        const res = await fetch(`${API_BASE}/flowtask/projects`, {
          headers: getAuthHeaders(),
          ...(ac ? { signal: ac.signal } : {}),
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (cancelled || ac?.signal.aborted || activeAccountKeyRef.current !== capturedKey) return;
        const list = Array.isArray(data?.projects) ? data.projects : [];
        if (capturedUserId) writeSidebarProjects(capturedUserId, list);
        const nextFp = projectListFingerprint(list);
        if (
          projectsFingerprintRef.current.accountKey !== capturedKey ||
          nextFp !== projectsFingerprintRef.current.fp
        ) {
          projectsFingerprintRef.current = { accountKey: capturedKey, fp: nextFp };
          setProjects(list, capturedKey);
        }
      } catch (e) {
        if (!cancelled && e?.name !== 'AbortError' && activeAccountKeyRef.current === capturedKey) {
          setProjectsError(e?.message || String(e));
          console.warn('flowtask projects load failed:', e);
        }
      } finally {
        if (!cancelled && activeAccountKeyRef.current === capturedKey) setProjectsLoading(false);
      }
    };
    load();
    const handleChanged = () => load();
    window.addEventListener('flowtask-projects-changed', handleChanged);
    return () => {
      cancelled = true;
      try { activeAc?.abort(); } catch { /* ignore */ }
      window.removeEventListener('flowtask-projects-changed', handleChanged);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authenticated, accountKey, getAuthHeaders]);

  /** 拉单个项目的子文件夹列表；失败时不抛，仅置空。 */
  const loadFoldersForProject = useCallback(
    async (pid) => {
      const id = String(pid || '').trim();
      const capturedKey = activeAccountKeyRef.current;
      if (!id || !capturedKey) return;
      try {
        const res = await fetch(
          `${API_BASE}/flowtask/projects/${encodeURIComponent(id)}/folders`,
          { headers: getAuthHeaders() },
        );
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (activeAccountKeyRef.current !== capturedKey) return;
        const list = Array.isArray(data?.folders) ? data.folders : [];
        setFoldersByProject((prev) => ({ ...prev, [id]: list }), capturedKey);
      } catch (e) {
        if (activeAccountKeyRef.current !== capturedKey) return;
        console.warn('flowtask folders load failed for', id, e);
        setFoldersByProject((prev) => ({ ...prev, [id]: [] }), capturedKey);
      }
    },
    [getAuthHeaders, setFoldersByProject],
  );

  /** 项目集合变化时：批量拉 folders；并监听 flowtask-folders-changed 触发增量刷新 */
  useEffect(() => {
    if (!authenticated || !accountKey) {
      setChatV2AwaitingByConv({});
      return undefined;
    }
    const capturedKey = accountKey;
    const capturedUserId = userIdForCache;
    let cancelled = false;
    const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const ids = projects.map((p) => String(p?.id || '')).filter(Boolean);
    if (ids.length === 0) {
      setFoldersByProject({}, capturedKey);
      return undefined;
    }
    (async () => {
      const entries = await Promise.all(
        ids.map(async (pid) => {
          try {
            const res = await fetch(
              `${API_BASE}/flowtask/projects/${encodeURIComponent(pid)}/folders`,
              { headers: getAuthHeaders(), ...(ac ? { signal: ac.signal } : {}) },
            );
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const data = await res.json();
            return [pid, Array.isArray(data?.folders) ? data.folders : []];
          } catch (e) {
            if (e?.name !== 'AbortError') console.warn('flowtask folders load failed for', pid, e);
            return [pid, []];
          }
        }),
      );
      if (cancelled || ac?.signal.aborted || activeAccountKeyRef.current !== capturedKey) return;
      const next = {};
      for (const [pid, list] of entries) next[pid] = list;
      if (capturedUserId) writeSidebarFoldersByProject(capturedUserId, next);
      const nextFp = foldersByProjectFingerprint(next);
      if (
        foldersFingerprintRef.current.accountKey !== capturedKey ||
        nextFp !== foldersFingerprintRef.current.fp
      ) {
        foldersFingerprintRef.current = { accountKey: capturedKey, fp: nextFp };
        setFoldersByProject(next, capturedKey);
      }
    })();

    const handleChanged = (ev) => {
      if (activeAccountKeyRef.current !== capturedKey) return;
      const pid = ev?.detail?.project_id ? String(ev.detail.project_id) : null;
      if (pid && ids.includes(pid)) {
        loadFoldersForProject(pid);
      } else {
        for (const p of ids) loadFoldersForProject(p);
      }
    };
    window.addEventListener('flowtask-folders-changed', handleChanged);
    return () => {
      cancelled = true;
      try { ac?.abort(); } catch { /* ignore */ }
      window.removeEventListener('flowtask-folders-changed', handleChanged);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projects, authenticated, accountKey]);

  /**
   * 侧栏 inbox SSE：常驻长连推送 running / unread / 结构变化（sidebar_refresh）。
   * 网络抖动或服务端重启会让 reader.read() 返回 done:true 或 throw；外层用 connect/scheduleReconnect
   * 做指数退避自愈（1s, 2s, 4s, 8s, 16s, 30s cap），重连后立刻 silent 拉一次列表 / 项目 / 文件夹，
   * 补齐断开期间漏掉的状态。组件卸载 / 账号切换时 cancelled=true + abort 当前 AC，定时器一并清掉。
   */
  useEffect(() => {
    if (!authenticated || !accountKey) {
      setChatV2AwaitingByConv({});
      return undefined;
    }
    const capturedKey = accountKey;
    let cancelled = false;
    let attempt = 0;
    let activeAc = null;
    let backoffTimer = null;

    const scheduleReconnect = () => {
      if (cancelled || backoffTimer != null || activeAccountKeyRef.current !== capturedKey) return;
      attempt += 1;
      const delay = Math.min(30_000, 1000 * Math.pow(2, Math.min(5, attempt - 1)));
      backoffTimer = window.setTimeout(() => {
        backoffTimer = null;
        if (cancelled || activeAccountKeyRef.current !== capturedKey) return;
        // 断线期间漏掉的会话 / 项目 / folders 用 silent 拉一次校正；事件触发各自的 reload
        try { loadConversations({ silent: true }); } catch { /* ignore */ }
        try { window.dispatchEvent(new Event('flowtask-projects-changed')); } catch { /* ignore */ }
        try { window.dispatchEvent(new CustomEvent('flowtask-folders-changed', { detail: {} })); } catch { /* ignore */ }
        connect();
      }, delay);
    };

    const handleSidebarRefresh = () => {
      if (cancelled || activeAccountKeyRef.current !== capturedKey) return;
      try { loadConversations({ silent: true }); } catch { /* ignore */ }
      try { window.dispatchEvent(new Event('flowtask-projects-changed')); } catch { /* ignore */ }
      try { window.dispatchEvent(new CustomEvent('flowtask-folders-changed', { detail: {} })); } catch { /* ignore */ }
    };

    const connect = async () => {
      if (cancelled || activeAccountKeyRef.current !== capturedKey) return;
      const ac = new AbortController();
      activeAc = ac;
      const connId = ++inboxConnectionSeqRef.current;
      try {
        const res = await fetch(`${API_BASE}/conversations/inbox/stream`, {
          headers: getAuthHeaders(),
          signal: ac.signal,
        });
        if (cancelled || ac.signal.aborted || activeAccountKeyRef.current !== capturedKey) return;
        if (!res.ok || !res.body) {
          throw new Error(`inbox stream HTTP ${res.status}`);
        }
        attempt = 0; // 成功握上就重置 backoff
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        while (!cancelled && activeAccountKeyRef.current === capturedKey) {
          const { done, value } = await reader.read();
          if (done || cancelled || activeAccountKeyRef.current !== capturedKey) break;
          buffer += decoder.decode(value, { stream: true });
          let sep;
          while ((sep = buffer.indexOf('\n\n')) !== -1) {
            const frame = buffer.slice(0, sep);
            buffer = buffer.slice(sep + 2);
            const dataLine = frame.split('\n').find((l) => l.startsWith('data:'));
            if (!dataLine) continue;
            const raw = dataLine.slice(5).trim();
            if (!raw) continue;
            if (cancelled || activeAccountKeyRef.current !== capturedKey) break;
            try {
              const msg = JSON.parse(raw);
              if (msg.type === 'conversation_archives') {
                // 绑定真实连接身份 connId（绝不随同连接重复 inbox_snapshot 重置），
                // 首帧标记仅在 sync 校验为有效归档帧后消费。
                try {
                  onArchiveFrameRef.current?.(msg, { connectionId: connId, accountKey: capturedKey });
                } catch {
                  /* ignore */
                }
              }
              if (msg.type === 'inbox_snapshot' && msg.running && typeof msg.running === 'object') {
                setChatV2RunningByConv(
                  Object.fromEntries(Object.entries(msg.running).filter(([, v]) => v === true)),
                  capturedKey,
                );
              }
              if (
                msg.type === 'inbox_snapshot' &&
                Object.prototype.hasOwnProperty.call(msg, 'unread') &&
                msg.unread &&
                typeof msg.unread === 'object'
              ) {
                const nextUnread = Object.fromEntries(
                  Object.entries(msg.unread).filter(([, v]) => v === true),
                );
                const nextManualUnread =
                  msg.manual_unread && typeof msg.manual_unread === 'object'
                    ? Object.fromEntries(
                        Object.entries(msg.manual_unread).filter(([, v]) => v === true),
                      )
                    : null;
                // 必须在派发 flopsInboxReconnected 之前同步更新 Chat 层的手动未读保护集，
                // 否则重连触发的 refetchConversationCanonical 会以默认 mark_read=true 把跨端手动未读洗掉。
                try {
                  onInboxUnreadSnapshotRef.current?.(nextUnread, nextManualUnread);
                } catch {
                  /* ignore */
                }
                setChatV2UnreadByConv(nextUnread, capturedKey);
              }
              if (
                msg.type === 'inbox_snapshot' &&
                msg.awaiting_user &&
                typeof msg.awaiting_user === 'object' &&
                !Array.isArray(msg.awaiting_user)
              ) {
                setChatV2AwaitingByConv((prev) => reduceAwaitingUserFromEvent(prev, msg));
              }
              if (['inbox_snapshot', 'cloud_background', 'task_status'].includes(msg.type)) {
                setBgTaskIdsByConv((prev) => reduceBackgroundTasks(prev, msg), capturedKey);
                if (msg.type === 'inbox_snapshot') window.dispatchEvent(new Event('flopsInboxReconnected'));
                if (msg.type === 'task_status') window.dispatchEvent(new CustomEvent('flopsInboxTaskStatus', {
                  detail: {deviceId: msg.device_id, conversationId: msg.conversation_id, taskId: msg.task_id},
                }));
              }
              if (msg.type === 'conversation_run' && msg.conversation_id != null) {
                const id = String(msg.conversation_id);
                setChatV2RunningByConv((prev) => {
                  const next = { ...prev };
                  if (msg.running) next[id] = true;
                  else delete next[id];
                  return next;
                }, capturedKey);
                // 透传给 Chat：当前打开的对话由空闲变运行（多为后台自主触发）→ Chat 自动订阅实时流
                try {
                  onConversationRunRef.current?.(id, !!msg.running);
                } catch {
                  /* ignore */
                }
              } else if (msg.type === 'conversation_history_changed' && msg.conversation_id != null) {
                onConversationHistoryChangedRef.current?.(String(msg.conversation_id));
              } else if (msg.type === 'conversation_unread' && msg.conversation_id != null) {
                const id = String(msg.conversation_id);
                setChatV2UnreadByConv((prev) => {
                  const next = { ...prev };
                  if (msg.unread) next[id] = true;
                  else delete next[id];
                  return next;
                }, capturedKey);
                try {
                  onConversationUnreadEventRef.current?.(
                    id,
                    Boolean(msg.unread),
                    typeof msg.reason === 'string' ? msg.reason : undefined,
                  );
                } catch {
                  /* ignore */
                }
              } else if (msg.type === 'conversation_awaiting_user' && msg.conversation_id != null) {
                setChatV2AwaitingByConv((prev) => reduceAwaitingUserFromEvent(prev, msg));
              } else if (msg.type === 'conversation_access_request' && msg.request_id) {
                /* 档 B 授权解密桥：agent 想读一条它无权解的加密对话，服务端来问用户。
                   inbox 流是用户级的（发起方对话未必开着），这里只负责把事件转出去，
                   弹窗与密钥编排在 Chat 里做（那边才有 K_user / transport.pub / 对话上下文）。 */
                try {
                  window.dispatchEvent(new CustomEvent(CONVERSATION_ACCESS_REQUEST_EVENT, {
                    detail: {
                      requestId: String(msg.request_id),
                      requesterConversationId: String(msg.requester_conversation_id || ''),
                      targetConversationId: String(msg.target_conversation_id || ''),
                      reason: String(msg.reason || ''),
                    },
                  }));
                } catch { /* ignore */ }
              } else if (msg.type === 'conversation_titles_request' && msg.request_id) {
                /* 批量标题解密授权：agent 调 list_conversations 想看 N 个加密对话的标题，
                   服务端来问用户。弹窗与批量解密在 Chat 里做（那边有 K_user）。 */
                try {
                  window.dispatchEvent(new CustomEvent(CONVERSATION_TITLES_REQUEST_EVENT, {
                    detail: {
                      requestId: String(msg.request_id),
                      requesterConversationId: String(msg.requester_conversation_id || ''),
                      count: Number(msg.count || 0),
                      targetIds: Array.isArray(msg.target_ids) ? msg.target_ids.map(String) : [],
                    },
                  }));
                } catch { /* ignore */ }
              } else if (msg.type === 'subagent_child_spawned' && msg.child_conversation_id) {
                /* eager-mint：服务端刚 spawn 了一条加密子对话，趁客户端此刻手里有父对话的
                   K_conv，赶紧把子对话 mint 成 direct。纯后台，不打扰用户。 */
                try {
                  window.dispatchEvent(new CustomEvent(SUBAGENT_CHILD_SPAWNED_EVENT, {
                    detail: {
                      childConversationId: String(msg.child_conversation_id),
                      parentConversationId: String(msg.parent_conversation_id || ''),
                    },
                  }));
                } catch { /* ignore */ }
              } else if (msg.type === 'sidebar_refresh') {
                // 自己刚写的回声：服务端把发起方 X-Client-Instance-Id 当 origin_client_instance_id
                // 回带，本标签匹配就 skip，免去无用的 silent fetch（同思路：FlowTask App.jsx 用
                // origin_client_instance_id 过滤多设备协作回声）
                const origin = msg.origin_client_instance_id;
                if (origin && String(origin) === getFlopsClientInstanceId()) {
                  // self-originated, skip
                } else {
                  handleSidebarRefresh();
                }
              }
            } catch {
              /* ignore bad JSON */
            }
          }
        }
      } catch (e) {
        if (cancelled) return;
        if (e?.name !== 'AbortError') {
          console.warn('inbox stream:', e);
        }
      } finally {
        if (activeAc === ac) activeAc = null;
      }
      if (!cancelled) scheduleReconnect();
    };

    connect();
    return () => {
      cancelled = true;
      if (activeAc) {
        try { activeAc.abort(); } catch { /* ignore */ }
      }
      if (backoffTimer != null) {
        clearTimeout(backoffTimer);
        backoffTimer = null;
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authenticated, accountKey]);

  const clearArchivingOut = useCallback((expectedId = null) => {
    if (expectedId != null && archivingOutIdRef.current !== expectedId) return;
    if (archivingOutTimerRef.current != null) {
      clearTimeout(archivingOutTimerRef.current);
      archivingOutTimerRef.current = null;
    }
    archivingOutIdRef.current = null;
    setArchivingOutId(null);
  }, []);

  /** 账号切换 / 登出时清理归档视图与过渡动画状态 */
  useEffect(() => {
    clearArchivingOut();
    setUnarchiveInIds(new Set());
    fetchedMissingArchiveIdsRef.current = new Set();
  }, [authenticated, accountKey, clearArchivingOut]);

  /** 无归档入口且无已归档项时自动退出「仅已归档」筛选视图 */
  useEffect(() => {
    if (!canOpenArchivedView && listView === 'archived') {
      setListView('active');
    }
  }, [canOpenArchivedView, listView, setListView]);

  /** 别端新建并归档的会话可能尚未出现在本地 conversations：按需静默拉一次列表对齐卡片 */
  useEffect(() => {
    if (!authenticated || !archivedIds || archivedIds.size === 0) return;
    const known = new Set(conversations.map((c) => String(c.id)));
    const missing = [];
    for (const id of archivedIds) {
      const sid = String(id);
      if (!known.has(sid) && !fetchedMissingArchiveIdsRef.current.has(sid)) {
        missing.push(sid);
      }
    }
    if (missing.length === 0) return;
    missing.forEach((sid) => fetchedMissingArchiveIdsRef.current.add(sid));
    void loadConversationsRef.current?.({ silent: true });
  }, [authenticated, archivedIds, conversations]);

  /** 当前路由会话所在项目 / 文件夹 -> 自动展开（不滚动） */
  useEffect(() => {
    if (!conversationId) return;
    const conv = conversations.find((c) => String(c.id) === String(conversationId));
    const pid = conv && typeof conv.flowtask_project_id === 'string' && conv.flowtask_project_id.trim()
      ? conv.flowtask_project_id.trim()
      : null;
    const fid = conv && typeof conv.flowtask_folder_id === 'string' && conv.flowtask_folder_id.trim()
      ? conv.flowtask_folder_id.trim()
      : null;
    if (pid) {
      setExpandedProjectIdsState((prev) => {
        if (prev.has(pid)) return prev;
        const next = new Set(prev);
        next.add(pid);
        setExpandedFlowtaskProjectIds(next);
        return next;
      });
    }
    if (fid) {
      setExpandedFolderIdsState((prev) => {
        if (prev.has(fid)) return prev;
        const next = new Set(prev);
        next.add(fid);
        setExpandedFlowtaskFolderIds(next);
        return next;
      });
    }
  }, [conversationId, conversations]);

  useEffect(() => {
    return () => {
      if (archivingOutTimerRef.current != null) {
        clearTimeout(archivingOutTimerRef.current);
        archivingOutTimerRef.current = null;
      }
      archivingOutIdRef.current = null;
    };
  }, []);

  /**
   * S9：打开父对话时会顺带解出它名下所有加密子对话的 K_conv。那一刻侧栏这些子会话
   * 还锁着（显示「需先打开发起它的对话」），而列表数据本身一个字节都没变 ——
   * 指纹比对不会触发重渲染。所以监听这个广播，拿原始密文列表重解一遍标题。
   */
  useEffect(() => {
    const onKConvCacheUpdated = () => {
      const snap = conversationsRawRef.current;
      if (!snap || snap.accountKey !== activeAccountKeyRef.current) return;
      const raw = snap.raw;
      if (!Array.isArray(raw) || raw.length === 0) return;
      setConversations(decryptConvListTitles(raw), snap.accountKey);
    };
    window.addEventListener(KCONV_CACHE_UPDATED_EVENT, onKConvCacheUpdated);
    return () => window.removeEventListener(KCONV_CACHE_UPDATED_EVENT, onKConvCacheUpdated);
  }, [setConversations]);

  /**
   * 列表驱动自动 mint：把列表里所有 pre-mint 的加密子对话就地升级成 direct。
   *
   * eager-mint 靠 SSE subagent_child_spawned 触发，客户端不在线（或那条事件丢了）时
   * spawn 出来的子对话就一直停在 pre-mint —— 侧栏显示「子对话 · 待解锁」，得等用户点进去
   * 才自愈。这里在每次拉完列表后顺手扫一遍，用户既不用打开侧栏、也不用打开子对话。
   *
   * 父对话是普通加密对话、自带 K_user 包的 k_conv_blob，所以本端有 K_user 就能现场派出
   * 父 K_conv —— 不需要用户「打开过」父对话。真拿不到（父被删）就跳过，保持锁定态。
   */
  const autoMintFromList = useCallback(async (rawList) => {
    if (!authenticated || !Array.isArray(rawList) || rawList.length === 0) return;
    try {
      const minted = await autoMintPreMintChildren(rawList, {
        fetchConvMeta: async (cid) => {
          const res = await fetch(
            `${API_BASE}/conversations/${encodeURIComponent(cid)}/meta`,
            { headers: getAuthHeaders() },
          );
          return res.ok ? res.json() : null;
        },
        getKUserBytes: () => {
          const kUserStr = window.localStorage?.getItem('flops_kUser');
          if (!kUserStr) return null;
          try { return base64ToBytes(kUserStr); } catch { return null; }
        },
        upgradeChildKConv: async (cid, blobB64) => {
          const res = await fetch(
            `${API_BASE}/conversations/${encodeURIComponent(cid)}/upgrade_encrypted_kconv`,
            {
              method: 'POST',
              headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
              body: JSON.stringify({ k_conv_blob: blobB64 }),
            },
          );
          return res.ok;
        },
      });
      if (minted > 0) {
        // mint 过程中子对话的 K_conv 已经进了缓存 → 先就地把标题解出来（不必等下一轮网络），
        // 再静默重拉一次列表让服务端那份 meta（k_conv_blob / k_conv_source）也对齐。
        notifyKConvCacheUpdated(minted);
        void loadConversationsRef.current?.({ silent: true });
      }
    } catch (e) {
      console.warn('[auto-mint] 列表扫描失败（不影响列表显示）:', e?.message || e);
    }
  }, [authenticated, getAuthHeaders]);

  /** loadConversations 定义在下面、autoMintFromList 又要回调它 —— 用 ref 绕开 TDZ。 */
  const loadConversationsRef = useRef(null);

  const loadConversations = async (opts = {}) => {
    const silent = Boolean(opts.silent);
    const capturedKey = activeAccountKeyRef.current;
    const capturedUserId = userIdForCache;
    if (!capturedKey) return;
    try { loadConversationsAcRef.current?.abort(); } catch { /* ignore */ }
    const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
    loadConversationsAcRef.current = ac;
    const reqSeq = ++loadConversationsSeqRef.current;
    try {
      if (!silent) setLoading(true, capturedKey);
      const response = await fetch(`${API_BASE}/conversations`, {
        headers: getAuthHeaders(),
        ...(ac ? { signal: ac.signal } : {}),
      });
      if (ac?.signal.aborted || activeAccountKeyRef.current !== capturedKey || reqSeq !== loadConversationsSeqRef.current) {
        return;
      }
      if (response.ok) {
        const dataRaw = await response.json();
        if (ac?.signal.aborted || activeAccountKeyRef.current !== capturedKey || reqSeq !== loadConversationsSeqRef.current) {
          return;
        }
        const data = decryptConvListTitles(dataRaw);
        if (Array.isArray(dataRaw)) {
          conversationsRawRef.current = { accountKey: capturedKey, raw: dataRaw };
        }
        // SWR：缓存写服务端 raw（仍是 ciphertext，与 zero-plaintext 约定一致）
        if (capturedUserId && Array.isArray(dataRaw)) {
          writeSidebarConversations(capturedUserId, dataRaw);
        }
        // 内容指纹相同就不真 setState，避免列表 / 虚拟器多余 rerender
        const nextFp = conversationListFingerprint(dataRaw);
        if (
          conversationsFingerprintRef.current.accountKey !== capturedKey ||
          nextFp !== conversationsFingerprintRef.current.fp
        ) {
          conversationsFingerprintRef.current = { accountKey: capturedKey, fp: nextFp };
          setConversations(data, capturedKey);
        }
        setChatV2RunningByConv((prev) => {
          const next = { ...prev };
          data.forEach((c) => {
            if (Object.prototype.hasOwnProperty.call(c, 'chat_v2_running')) {
              if (c.chat_v2_running) next[c.id] = true;
              else delete next[c.id];
            }
          });
          return next;
        }, capturedKey);
        setChatV2UnreadByConv((prev) => {
          const next = { ...prev };
          data.forEach((c) => {
            if (Object.prototype.hasOwnProperty.call(c, 'chat_v2_unread')) {
              if (c.chat_v2_unread) next[c.id] = true;
              else delete next[c.id];
            }
          });
          return next;
        }, capturedKey);
        setChatV2AwaitingByConv((prev) => mergeAwaitingUserFromList(prev, data), capturedKey);
        // 列表已经渲染出去了，mint 在后台补做，不 await（它要打好几趟网络）
        void autoMintFromList(dataRaw);
      }
    } catch (error) {
      if (error?.name !== 'AbortError' && activeAccountKeyRef.current === capturedKey) {
        console.error('加载对话列表失败:', error);
      }
    } finally {
      if (loadConversationsAcRef.current === ac) loadConversationsAcRef.current = null;
      if (!silent && activeAccountKeyRef.current === capturedKey && reqSeq === loadConversationsSeqRef.current) {
        setLoading(false, capturedKey);
      }
    }
  };
  loadConversationsRef.current = loadConversations;

  const handleConversationClick = (e, id) => {
    if (e.metaKey || e.ctrlKey) {
      e.preventDefault();
      openConversationInNewBrowserTab(id);
      return;
    }
    // 若用户再次显式点击当前正打开且手动标为未读的对话，释放保护并触发一次清未读。
    if (id === conversationId && chatV2UnreadByConv[id]) {
      onClearActiveUnread?.(id);
    }
    navigate(`/c/${id}`);
  };

  const handleDeleteConversation = async (e, id) => {
    e.stopPropagation();
    if (!confirm('确定要删除这个对话吗？')) return;
    const capturedKey = activeAccountKeyRef.current;
    const capturedUserId = userIdForCache;
    const sid = String(id);
    if (!capturedKey) return;

    try {
      const response = await fetch(`${API_BASE}/conversations/${id}`, {
        method: 'DELETE',
        headers: withClientInstanceHeader(getAuthHeaders()),
      });
      if (activeAccountKeyRef.current !== capturedKey) return;
      if (response.ok) {
        // 使此前在途的列表拉取全部失效，防止删除前的 GET 回包把已删会话重新带回列表
        loadConversationsSeqRef.current += 1;
        try { loadConversationsAcRef.current?.abort(); } catch { /* ignore */ }
        loadConversationsAcRef.current = null;

        if (conversationsRawRef.current.accountKey === capturedKey) {
          const nextRaw = (conversationsRawRef.current.raw || []).filter((c) => String(c.id) !== sid);
          conversationsRawRef.current = { accountKey: capturedKey, raw: nextRaw };
          conversationsFingerprintRef.current = {
            accountKey: capturedKey,
            fp: conversationListFingerprint(nextRaw),
          };
          if (capturedUserId) {
            writeSidebarConversations(capturedUserId, nextRaw);
          }
        }
        setConversations((prev) => prev.filter((c) => String(c.id) !== sid), capturedKey);
        clearArchivingOut(sid);
        onConversationDeletedRef.current?.(sid);
        void onRefreshArchivesRef.current?.();
        try {
          window.dispatchEvent(new CustomEvent('flowdocDocTreeChanged'));
        } catch { /* ignore */ }
        setUnarchiveInIds((prev) => {
          if (!prev.has(sid)) return prev;
          const n = new Set(prev);
          n.delete(sid);
          return n;
        });
        setChatV2RunningByConv((prev) => {
          const next = { ...prev };
          delete next[id];
          delete next[sid];
          return next;
        }, capturedKey);
        setChatV2UnreadByConv((prev) => {
          const next = { ...prev };
          delete next[id];
          delete next[sid];
          return next;
        }, capturedKey);
        setChatV2AwaitingByConv((prev) => removeConversationFromAwaitingUser(prev, id), capturedKey);
        if (
          activeAccountKeyRef.current === capturedKey &&
          String(activeConversationIdRef.current || '') === sid
        ) {
          navigate('/');
        }
      } else {
        let errJson = null;
        try {
          errJson = await response.json();
        } catch { /* ignore */ }
        const parsed = parseDeleteConversationError(response.status, errJson);
        if (parsed.pendingRecovery) {
          setConversations(
            (prev) => markConversationDeletingInList(prev, sid, parsed.message),
            capturedKey,
          );
          if (conversationsRawRef.current.accountKey === capturedKey) {
            const nextRaw = markConversationDeletingInList(
              conversationsRawRef.current.raw || [],
              sid,
              parsed.message,
            );
            conversationsRawRef.current = { accountKey: capturedKey, raw: nextRaw };
          }
          if (
            activeAccountKeyRef.current === capturedKey &&
            String(activeConversationIdRef.current || '') === sid
          ) {
            navigate('/');
          }
        }
        alert(parsed.message);
      }
    } catch (error) {
      if (activeAccountKeyRef.current === capturedKey) {
        console.error('删除对话失败:', error);
      }
    }
  };

  const handleArchiveConversation = useCallback(
    (e, id) => {
      e.stopPropagation();
      if (!canArchive || !onSetConversationArchived) return;
      const sid = String(id);
      if (archivingOutIdRef.current === sid) return;
      const capturedKey = activeAccountKeyRef.current;

      // 仅在「相同分组」内找邻居：跨项目跳走会让用户更困惑
      const conv = conversations.find((c) => String(c.id) === sid);
      const pid = conv && typeof conv.flowtask_project_id === 'string' && conv.flowtask_project_id.trim()
        ? conv.flowtask_project_id.trim()
        : null;
      const peers = conversations.filter((c) => {
        const cpid = typeof c?.flowtask_project_id === 'string' && c.flowtask_project_id.trim()
          ? c.flowtask_project_id.trim()
          : null;
        return cpid === pid && !archivedIds.has(String(c.id));
      });
      const idx = peers.findIndex((c) => String(c.id) === sid);
      let neighborId = null;
      if (idx >= 0) {
        if (idx < peers.length - 1) neighborId = peers[idx + 1].id;
        else if (idx > 0) neighborId = peers[idx - 1].id;
      }

      const wasActive = String(conversationId || '') === sid;
      const targetPath = neighborId != null ? `/c/${neighborId}` : '/';

      // 非乐观：等待服务端/本地归档确认成功后再改变列表与导航，避免失败或超时前提前隐藏/跳离当前对话。
      void Promise.resolve(onSetConversationArchived(sid, true))
        .then(() => {
          if (activeAccountKeyRef.current !== capturedKey) return;
          if (wasActive && String(activeConversationIdRef.current || '') === sid) {
            navigate(targetPath);
          }
        })
        .catch((err) => {
          clearArchivingOut(sid);
          if (!err?.disposed) {
            console.error('归档对话失败:', err);
          }
        });
    },
    [
      canArchive,
      archivedIds,
      clearArchivingOut,
      conversationId,
      conversations,
      navigate,
      onSetConversationArchived,
    ],
  );

  const handleArchiveOutAnimationEnd = useCallback(
    (e, convId) => {
      if (e.target !== e.currentTarget) return;
      if (e.animationName !== ARCHIVE_OUT_ANIMATION_NAME) return;
      const sid = String(convId);
      clearArchivingOut(sid);
    },
    [clearArchivingOut],
  );

  const handleUnarchiveConversation = useCallback(
    (e, id) => {
      e.stopPropagation();
      if (!onSetConversationArchived) return;
      const sid = String(id);
      clearArchivingOut(sid);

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

      void Promise.resolve(onSetConversationArchived(sid, false)).catch((err) => {
        setUnarchiveInIds((prev) => {
          if (!prev.has(sid)) return prev;
          const n = new Set(prev);
          n.delete(sid);
          return n;
        });
        if (!err?.disposed) {
          console.error('取消归档失败:', err);
        }
      });
    },
    [clearArchivingOut, onSetConversationArchived],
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

  const toggleProjectExpanded = useCallback((pid) => {
    setExpandedProjectIdsState((prev) => {
      const next = new Set(prev);
      if (next.has(pid)) next.delete(pid);
      else next.add(pid);
      setExpandedFlowtaskProjectIds(next);
      return next;
    });
  }, []);

  /** 点击项目名称进入详情时：保证侧栏展开，便于同时看到子会话 */
  const ensureProjectExpanded = useCallback((pid) => {
    const s = String(pid || '').trim();
    if (!s) return;
    setExpandedProjectIdsState((prev) => {
      if (prev.has(s)) return prev;
      const next = new Set(prev);
      next.add(s);
      setExpandedFlowtaskProjectIds(next);
      return next;
    });
  }, []);

  const handleProjectNavigateClick = useCallback(
    (e, pid) => {
      const id = String(pid || '').trim();
      if (!id) return;
      if (e.metaKey || e.ctrlKey) {
        e.preventDefault();
        window.open(`/project/${encodeURIComponent(id)}`, '_blank', 'noopener,noreferrer');
        return;
      }
      ensureProjectExpanded(id);
      navigate(`/project/${encodeURIComponent(id)}`);
    },
    [ensureProjectExpanded, navigate],
  );

  const toggleProjectArchivedExpanded = useCallback((pid) => {
    setProjectArchivedExpandedIdsState((prev) => {
      const next = new Set(prev);
      if (next.has(pid)) next.delete(pid);
      else next.add(pid);
      setProjectArchivedExpandedIds(next);
      return next;
    });
  }, []);

  const toggleGlobalArchivedExpanded = useCallback(() => {
    setGlobalArchivedExpandedState((prev) => {
      const next = !prev;
      setGlobalArchivedSectionExpanded(next);
      return next;
    });
  }, []);

  const toggleFolderExpanded = useCallback((fid) => {
    setExpandedFolderIdsState((prev) => {
      const s = String(fid || '');
      if (!s) return prev;
      const next = new Set(prev);
      if (next.has(s)) next.delete(s);
      else next.add(s);
      setExpandedFlowtaskFolderIds(next);
      return next;
    });
  }, []);

  const ensureFolderExpanded = useCallback((fid) => {
    const s = String(fid || '').trim();
    if (!s) return;
    setExpandedFolderIdsState((prev) => {
      if (prev.has(s)) return prev;
      const next = new Set(prev);
      next.add(s);
      setExpandedFlowtaskFolderIds(next);
      return next;
    });
  }, []);

  /**
   * 通过统一的 /placement 端点设置会话归属。
   *   targetProjectId === null         => 移出项目（同时清空 folder）
   *   targetProjectId 字符串 + folder=null => 移入项目根（清空 folder）
   *   targetFolderId 字符串            => 移入指定 folder（项目自动跟随该 folder）
   * 乐观更新本地 conversations，失败回滚；同时维护本地 foldersByProject 计数。
   */
  const reassignConversationPlacement = useCallback(
    async (convId, { projectId: targetProjectId, folderId: targetFolderId } = {}) => {
      const sid = String(convId);
      const conv = conversations.find((c) => String(c.id) === sid);
      if (!conv) return false;
      const prevProj = typeof conv.flowtask_project_id === 'string' && conv.flowtask_project_id.trim()
        ? conv.flowtask_project_id.trim()
        : null;
      const prevFolder = typeof conv.flowtask_folder_id === 'string' && conv.flowtask_folder_id.trim()
        ? conv.flowtask_folder_id.trim()
        : null;

      let nextProj = prevProj;
      if (targetProjectId !== undefined) {
        nextProj = targetProjectId == null ? null : String(targetProjectId).trim() || null;
      }
      let nextFolder = prevFolder;
      if (targetFolderId !== undefined) {
        nextFolder = targetFolderId == null ? null : String(targetFolderId).trim() || null;
      }
      // 不变量：换 project 一定清 folder
      if (nextProj !== prevProj && targetFolderId === undefined) {
        nextFolder = null;
      }
      if (nextProj === prevProj && nextFolder === prevFolder) return false;

      const body = {};
      if (targetProjectId !== undefined || nextProj !== prevProj) {
        body.flowtask_project_id = nextProj;
      }
      if (targetFolderId !== undefined || nextFolder !== prevFolder) {
        body.flowtask_folder_id = nextFolder;
      }

      // 乐观更新
      setConversations((list) =>
        list.map((c) =>
          String(c.id) === sid
            ? { ...c, flowtask_project_id: nextProj, flowtask_folder_id: nextFolder }
            : c,
        ),
      );
      try {
        const res = await fetch(
          `${API_BASE}/conversations/${encodeURIComponent(sid)}/placement`,
          {
            method: 'POST',
            headers: withClientInstanceHeader({
              ...getAuthHeaders(),
              'Content-Type': 'application/json',
            }),
            body: JSON.stringify(body),
          },
        );
        if (!res.ok) {
          let detail = '';
          try {
            const j = await res.json();
            detail = j?.detail || j?.message || '';
          } catch {
            /* ignore */
          }
          throw new Error(detail || `HTTP ${res.status}`);
        }
        // 成功：自动展开目标
        if (nextProj) {
          setExpandedProjectIdsState((p) => {
            if (p.has(nextProj)) return p;
            const n = new Set(p);
            n.add(nextProj);
            setExpandedFlowtaskProjectIds(n);
            return n;
          });
        }
        if (nextFolder) ensureFolderExpanded(nextFolder);
        // folder 计数变化时刷新该项目 folders 列表（拉新 conversation_count）
        if (prevFolder !== nextFolder) {
          if (prevProj) loadFoldersForProject(prevProj);
          if (nextProj && nextProj !== prevProj) loadFoldersForProject(nextProj);
          if (nextProj && nextProj === prevProj) loadFoldersForProject(nextProj);
        }
        return true;
      } catch (e) {
        console.warn('reassign conversation placement failed:', e);
        // 回滚
        setConversations((list) =>
          list.map((c) =>
            String(c.id) === sid
              ? { ...c, flowtask_project_id: prevProj, flowtask_folder_id: prevFolder }
              : c,
          ),
        );
        return false;
      }
    },
    [conversations, ensureFolderExpanded, getAuthHeaders, loadFoldersForProject],
  );

  const reassignConversationToProject = useCallback(
    (convId, targetProjectId) =>
      reassignConversationPlacement(convId, { projectId: targetProjectId, folderId: null }),
    [reassignConversationPlacement],
  );

  const reassignConversationToFolder = useCallback(
    (convId, targetFolder) => {
      const fid = targetFolder ? String(targetFolder.id) : null;
      const fpid = targetFolder ? String(targetFolder.project_id) : null;
      return reassignConversationPlacement(convId, { projectId: fpid, folderId: fid });
    },
    [reassignConversationPlacement],
  );

  const openCreateProjectDialog = useCallback(() => setCreateProjectDialogOpen(true), []);
  const closeCreateProjectDialog = useCallback(() => setCreateProjectDialogOpen(false), []);

  const openCreateFolderDialog = useCallback((project) => {
    if (!project || !project.id) return;
    setCreateFolderTarget({ id: String(project.id), name: project.name || '' });
  }, []);
  const closeCreateFolderDialog = useCallback(() => setCreateFolderTarget(null), []);
  const handleFolderCreated = useCallback(
    (folder) => {
      if (!folder || !folder.id || !folder.project_id) return;
      const pid = String(folder.project_id);
      const fid = String(folder.id);
      // 乐观插入
      setFoldersByProject((prev) => {
        const cur = Array.isArray(prev[pid]) ? prev[pid] : [];
        if (cur.some((f) => String(f.id) === fid)) return prev;
        return { ...prev, [pid]: [...cur, { ...folder, conversation_count: 0 }] };
      });
      // 自动展开父项目 + 新文件夹
      setExpandedProjectIdsState((p) => {
        if (p.has(pid)) return p;
        const n = new Set(p);
        n.add(pid);
        setExpandedFlowtaskProjectIds(n);
        return n;
      });
      ensureFolderExpanded(fid);
      // 通知其他订阅者刷新
      window.dispatchEvent(
        new CustomEvent('flowtask-folders-changed', { detail: { project_id: pid } }),
      );
    },
    [ensureFolderExpanded],
  );

  /** 进入内联重命名态 */
  const beginRenameFolder = useCallback((folder) => {
    if (!folder || !folder.id) return;
    setRenamingFolderId(String(folder.id));
    setRenamingFolderDraft(String(folder.name || ''));
  }, []);

  const cancelRenameFolder = useCallback(() => {
    setRenamingFolderId(null);
    setRenamingFolderDraft('');
  }, []);

  const commitRenameFolder = useCallback(
    async (folder) => {
      if (!folder || !folder.id) return;
      const fid = String(folder.id);
      const pid = String(folder.project_id || '');
      const trimmed = renamingFolderDraft.trim();
      const oldName = String(folder.name || '');
      if (!trimmed || trimmed === oldName) {
        cancelRenameFolder();
        return;
      }
      // 乐观更新
      setFoldersByProject((prev) => {
        const cur = Array.isArray(prev[pid]) ? prev[pid] : [];
        return {
          ...prev,
          [pid]: cur.map((f) => (String(f.id) === fid ? { ...f, name: trimmed } : f)),
        };
      });
      cancelRenameFolder();
      try {
        const res = await fetch(`${API_BASE}/flowtask/folders/${encodeURIComponent(fid)}`, {
          method: 'PATCH',
          headers: withClientInstanceHeader({
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          }),
          body: JSON.stringify({ name: trimmed }),
        });
        if (!res.ok) {
          let detail = '';
          try {
            const j = await res.json();
            detail = j?.detail || j?.message || '';
          } catch {
            /* ignore */
          }
          throw new Error(detail || `HTTP ${res.status}`);
        }
        window.dispatchEvent(
          new CustomEvent('flowtask-folders-changed', { detail: { project_id: pid } }),
        );
      } catch (e) {
        console.warn('rename folder failed:', e);
        // 回滚
        setFoldersByProject((prev) => {
          const cur = Array.isArray(prev[pid]) ? prev[pid] : [];
          return {
            ...prev,
            [pid]: cur.map((f) => (String(f.id) === fid ? { ...f, name: oldName } : f)),
          };
        });
        alert(`重命名失败：${e?.message || e}`);
      }
    },
    [cancelRenameFolder, getAuthHeaders, renamingFolderDraft],
  );

  const handleDeleteFolder = useCallback(
    async (folder) => {
      if (!folder || !folder.id) return;
      const fid = String(folder.id);
      const pid = String(folder.project_id || '');
      const cnt = Number(folder.conversation_count || 0);
      let confirmMsg;
      if (cnt > 0) {
        confirmMsg = `删除文件夹「${folder.name || '(未命名)'}」？\n其中 ${cnt} 条对话将保留并移出该文件夹（仅解除归属）。`;
      } else {
        confirmMsg = `删除文件夹「${folder.name || '(未命名)'}」？`;
      }
      if (!confirm(confirmMsg)) return;
      // 乐观移除
      setFoldersByProject((prev) => {
        const cur = Array.isArray(prev[pid]) ? prev[pid] : [];
        return {
          ...prev,
          [pid]: cur.filter((f) => String(f.id) !== fid),
        };
      });
      // 本地把该文件夹下的会话立即移出（与后端 soft delete 行为一致），避免 UI 暂时空白
      setConversations((list) =>
        list.map((c) =>
          String(c.flowtask_folder_id || '') === fid
            ? { ...c, flowtask_folder_id: null }
            : c,
        ),
      );
      try {
        const res = await fetch(`${API_BASE}/flowtask/folders/${encodeURIComponent(fid)}`, {
          method: 'DELETE',
          headers: withClientInstanceHeader(getAuthHeaders()),
        });
        if (!res.ok) {
          let detail = '';
          try {
            const j = await res.json();
            detail = j?.detail || j?.message || '';
          } catch {
            /* ignore */
          }
          throw new Error(detail || `HTTP ${res.status}`);
        }
        window.dispatchEvent(
          new CustomEvent('flowtask-folders-changed', { detail: { project_id: pid } }),
        );
        // 触发一次会话列表刷新，校准服务端状态
        window.dispatchEvent(new Event('conversation-changed'));
      } catch (e) {
        console.warn('delete folder failed:', e);
        alert(`删除失败：${e?.message || e}`);
        // 失败：拉一次实际状态修正前端
        if (pid) loadFoldersForProject(pid);
        loadConversations({ silent: true });
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [getAuthHeaders, loadFoldersForProject],
  );
  const handleProjectCreated = useCallback((proj) => {
    if (!proj || !proj.id) return;
    const pid = String(proj.id);
    // 乐观插入项目列表（按名称简单后置；真实顺序由下一次 GET /api/flowtask/projects 校准）
    setProjects((prev) => {
      if (prev.some((p) => String(p.id) === pid)) return prev;
      return [
        ...prev,
        {
          id: pid,
          name: proj.name || '(未命名)',
          description: proj.description || '',
          conversation_count: 0,
        },
      ];
    });
    setExpandedProjectIdsState((p) => {
      if (p.has(pid)) return p;
      const n = new Set(p);
      n.add(pid);
      setExpandedFlowtaskProjectIds(n);
      return n;
    });
    // 通知其他订阅者刷新
    window.dispatchEvent(new Event('flowtask-projects-changed'));
  }, []);

  /** 拖拽辅助：从 DataTransfer 取出会话 id，找不到则回退到 ref */
  const readDraggedConversationId = useCallback((e) => {
    try {
      const fromDt = e.dataTransfer?.getData('application/x-flops-conversation-id');
      if (fromDt) return fromDt;
    } catch {
      /* dragover 阶段大多浏览器无法读取，故有 ref 回退 */
    }
    return dragSourceConvIdRef.current;
  }, []);

  const handleConversationDragStart = useCallback((e, convId) => {
    const sid = String(convId);
    dragSourceConvIdRef.current = sid;
    try {
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('application/x-flops-conversation-id', sid);
      e.dataTransfer.setData('text/plain', sid);
    } catch {
      /* ignore */
    }
  }, []);

  const handleConversationDragEnd = useCallback(() => {
    dragSourceConvIdRef.current = null;
    setDropTarget(null);
  }, []);

  const isDragInProgress = useCallback(() => Boolean(dragSourceConvIdRef.current), []);

  const handleProjectRowDragOver = useCallback(
    (e, projectId) => {
      if (!isDragInProgress()) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      const key = `project:${String(projectId)}`;
      setDropTarget((prev) => (prev === key ? prev : key));
    },
    [isDragInProgress],
  );

  const handleProjectRowDragLeave = useCallback((e, projectId) => {
    const key = `project:${String(projectId)}`;
    setDropTarget((prev) => (prev === key ? null : prev));
  }, []);

  const handleProjectRowDrop = useCallback(
    async (e, projectId) => {
      if (!isDragInProgress()) return;
      e.preventDefault();
      const sid = readDraggedConversationId(e);
      setDropTarget(null);
      dragSourceConvIdRef.current = null;
      // 拖到项目根：项目设为 pid，folder 显式清空
      if (sid)
        await reassignConversationPlacement(sid, {
          projectId: String(projectId),
          folderId: null,
        });
    },
    [isDragInProgress, readDraggedConversationId, reassignConversationPlacement],
  );

  /**
   * 计算文件夹拖拽插入位置。返回 beforeFid（null = 拖到该 project 末尾），
   * 或 null 表示"无变化"（拖到自身相邻位置 / 拖到自身）。
   */
  const computeFolderInsertPos = useCallback(
    (e, targetFolder, srcFid, list) => {
      const targetFid = String(targetFolder.id);
      const idx = list.findIndex((x) => String(x.id) === targetFid);
      const srcIdx = list.findIndex((x) => String(x.id) === srcFid);
      if (idx < 0 || srcIdx < 0) return { changed: false, beforeFid: null };
      if (targetFid === srcFid) return { changed: false, beforeFid: null };
      const rect = e.currentTarget.getBoundingClientRect();
      const upper = e.clientY - rect.top < rect.height / 2;
      let beforeFid;
      if (upper) {
        beforeFid = targetFid;
      } else {
        const nextIdx = idx + 1;
        beforeFid = nextIdx < list.length ? String(list[nextIdx].id) : null;
      }
      // 相邻 no-op：拖到自身上沿 / 下沿
      if (beforeFid === srcFid) return { changed: false, beforeFid: null };
      if (idx === srcIdx - 1 && !upper) return { changed: false, beforeFid: null };
      if (idx === srcIdx + 1 && upper) return { changed: false, beforeFid: null };
      if (beforeFid === null && srcIdx === list.length - 1)
        return { changed: false, beforeFid: null };
      return { changed: true, beforeFid };
    },
    [],
  );

  const persistFolderReorder = useCallback(
    async (pid, folderIds) => {
      try {
        const res = await fetch(
          `${API_BASE}/flowtask/projects/${encodeURIComponent(pid)}/folders/reorder`,
          {
            method: 'POST',
            headers: withClientInstanceHeader({
              ...getAuthHeaders(),
              'Content-Type': 'application/json',
            }),
            body: JSON.stringify({ folder_ids: folderIds }),
          },
        );
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json().catch(() => ({}));
        const list = Array.isArray(data?.folders) ? data.folders : null;
        if (list) {
          setFoldersByProject((prev) => ({ ...prev, [pid]: list }));
        }
      } catch (err) {
        console.warn('folder reorder failed:', err);
        loadFoldersForProject(pid);
      }
    },
    [getAuthHeaders, loadFoldersForProject],
  );

  const handleFolderDragStart = useCallback((e, folder) => {
    e.stopPropagation();
    const fid = String(folder.id);
    const pid = String(folder.project_id || '');
    dragSourceFolderRef.current = { fid, pid };
    try {
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('application/x-flops-folder-id', fid);
      e.dataTransfer.setData('text/plain', fid);
    } catch {
      /* ignore */
    }
  }, []);

  const handleFolderDragEnd = useCallback(() => {
    dragSourceFolderRef.current = null;
    setFolderDropIndicator(null);
  }, []);

  const handleFolderRowDragOver = useCallback(
    (e, folder) => {
      const fid = String(folder.id);
      const pid = String(folder.project_id || '');
      // 1) 拖会话进入：保持原行为（整行高亮 = drop into folder）
      if (isDragInProgress()) {
        e.preventDefault();
        e.dataTransfer.dropEffect = 'move';
        const key = `folder:${fid}`;
        setDropTarget((prev) => (prev === key ? prev : key));
        return;
      }
      // 2) 拖文件夹：仅同 project 内允许
      const src = dragSourceFolderRef.current;
      if (src && src.pid === pid) {
        e.preventDefault();
        e.dataTransfer.dropEffect = 'move';
        const list = Array.isArray(foldersByProject?.[pid]) ? foldersByProject[pid] : [];
        const { changed, beforeFid } = computeFolderInsertPos(e, folder, src.fid, list);
        if (changed) {
          setFolderDropIndicator((prev) =>
            prev && prev.pid === pid && prev.beforeFid === beforeFid
              ? prev
              : { pid, beforeFid },
          );
        } else {
          setFolderDropIndicator((prev) => (prev ? null : prev));
        }
      }
    },
    [isDragInProgress, foldersByProject, computeFolderInsertPos],
  );

  const handleFolderRowDragLeave = useCallback((e, folderId) => {
    const key = `folder:${String(folderId)}`;
    setDropTarget((prev) => (prev === key ? null : prev));
    // folderDropIndicator 不在这里清：dragover 会持续重算，dragend / drop 会清
  }, []);

  const handleFolderRowDrop = useCallback(
    async (e, folder) => {
      // 优先识别文件夹拖拽（重排）
      const src = dragSourceFolderRef.current;
      const pid = String(folder.project_id || '');
      if (src && src.pid === pid) {
        e.preventDefault();
        const list = Array.isArray(foldersByProject?.[pid]) ? foldersByProject[pid] : [];
        const { changed, beforeFid } = computeFolderInsertPos(e, folder, src.fid, list);
        dragSourceFolderRef.current = null;
        setFolderDropIndicator(null);
        if (!changed) return;
        const srcIdx = list.findIndex((x) => String(x.id) === src.fid);
        if (srcIdx < 0) return;
        const moved = list[srcIdx];
        const rest = list.filter((_, i) => i !== srcIdx);
        let insertIdx;
        if (beforeFid === null) {
          insertIdx = rest.length;
        } else {
          insertIdx = rest.findIndex((x) => String(x.id) === beforeFid);
          if (insertIdx < 0) insertIdx = rest.length;
        }
        const next = [...rest.slice(0, insertIdx), moved, ...rest.slice(insertIdx)];
        setFoldersByProject((prev) => ({ ...prev, [pid]: next }));
        await persistFolderReorder(
          pid,
          next.map((x) => String(x.id)),
        );
        return;
      }
      // 否则按会话拖拽落入处理
      if (!isDragInProgress()) return;
      e.preventDefault();
      const sid = readDraggedConversationId(e);
      setDropTarget(null);
      dragSourceConvIdRef.current = null;
      if (sid && folder) await reassignConversationToFolder(sid, folder);
    },
    [
      isDragInProgress,
      readDraggedConversationId,
      reassignConversationToFolder,
      foldersByProject,
      computeFolderInsertPos,
      persistFolderReorder,
    ],
  );

  const handleRecentSectionDragOver = useCallback(
    (e) => {
      if (!isDragInProgress()) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      setDropTarget((prev) => (prev === 'recent' ? prev : 'recent'));
    },
    [isDragInProgress],
  );

  const handleRecentSectionDragLeave = useCallback(() => {
    setDropTarget((prev) => (prev === 'recent' ? null : prev));
  }, []);

  const handleRecentSectionDrop = useCallback(
    async (e) => {
      if (!isDragInProgress()) return;
      e.preventDefault();
      const sid = readDraggedConversationId(e);
      setDropTarget(null);
      dragSourceConvIdRef.current = null;
      if (sid) await reassignConversationToProject(sid, null);
    },
    [isDragInProgress, readDraggedConversationId, reassignConversationToProject],
  );

  const renderConversationRow = (conv, { archived, archivingOut, unarchiveIn, indented, depth } = {}) => {
    const isDeleting = isConversationDeleting(conv);
    return (
    <div
      className={`conversation-item ${conversationId === conv.id ? 'active' : ''}${
        archived ? ' conversation-item--archived' : ''
      }${archivingOut ? ' conversation-item--archiving-out' : ''}${
        unarchiveIn ? ' conversation-item--unarchive-in' : ''
      }${isDeleting ? ' conversation-item--deleting' : ''}${
        indented ? ' conversation-item--indented' : ''
      }${depth === 2 ? ' conversation-item--indented-2' : ''}`}
      data-archive-unconfirmed={unconfirmedArchiveIds.has(String(conv.id)) ? 'true' : undefined}
      data-conv-deleting={isDeleting ? 'true' : undefined}
      aria-busy={archivingOut || isDeleting ? true : undefined}
      draggable={!archivingOut && !unarchiveIn && !isDeleting}
      onDragStart={(ev) => !isDeleting && handleConversationDragStart(ev, conv.id)}
      onDragEnd={handleConversationDragEnd}
      onClick={(ev) =>
        !archivingOut && !unarchiveIn && !isDeleting && handleConversationClick(ev, conv.id)
      }
      onContextMenu={(ev) => {
        if (archivingOut || unarchiveIn || isDeleting) return;
        ev.preventDefault();
        ev.stopPropagation();
        const menuW = 176;
        const menuH = 180;
        const vw = typeof window !== 'undefined' ? window.innerWidth : 1280;
        const vh = typeof window !== 'undefined' ? window.innerHeight : 800;
        const x = Math.max(8, Math.min(ev.clientX, vw - menuW - 8));
        const y = Math.max(8, Math.min(ev.clientY, vh - menuH - 8));
        setRowContextMenu({ conv, archived: Boolean(archived), x, y });
      }}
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
          {conv.locked_reason === 'need_parent' ? (
            /* S9 加密子对话：钥匙在发起它的那个对话手里，本次会话还没打开过它。
               服务端落库的哨兵是 [encrypted title]，直接显示只会让人以为坏了。 */
            <span
              className="conversation-title-locked"
              title="这是子 agent 的对话，密钥由发起它的对话保管。先打开那个对话即可解锁。"
            >
              <svg
                width="11"
                height="11"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2.2"
                strokeLinecap="round"
                strokeLinejoin="round"
                aria-hidden="true"
              >
                <rect x="4" y="11" width="16" height="10" rx="2" />
                <path d="M8 11V7a4 4 0 0 1 8 0v4" />
              </svg>
              子对话 · 待解锁
            </span>
          ) : (
            conv.title || '新对话'
          )}
        </div>
        {/* 优先级 等待用户回应 > agent 在跑 > 后台任务在跑 > 未读，与 Desktop/Mobile 一致。
            四种状态四个图标：白色说话气泡内三个点（等待用户回应）/ 转圈（agent 正在答）/
            时钟（agent 没跑但挂着后台任务）/ 对勾（未读）。
            打开会话不清除等待用户回应，直到作答/确认/失效。 */}
        {(() => {
          const rowStatus = resolveConversationRowStatus({
            awaitingUser: Boolean(chatV2AwaitingByConv[conv.id]),
            running: Boolean(chatV2RunningByConv[conv.id]),
            hasBgTasks: Boolean(bgTaskIdsByConv[conv.id]),
            unread: Boolean(chatV2UnreadByConv[conv.id]),
          });
          if (rowStatus === 'awaiting_user') {
            return (
              <span
                className="inbox-awaiting-user"
                title="等待你回应"
                aria-label="等待你回应"
              >
                <svg
                  width="13"
                  height="13"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.1"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  aria-hidden="true"
                >
                  <path d="M7.9 20A9 9 0 1 0 4 16.1L2 22Z" />
                  <circle cx="8" cy="12" r="1.15" fill="currentColor" stroke="none" />
                  <circle cx="12" cy="12" r="1.15" fill="currentColor" stroke="none" />
                  <circle cx="16" cy="12" r="1.15" fill="currentColor" stroke="none" />
                </svg>
              </span>
            );
          }
          if (rowStatus === 'running') {
            return <span className="inbox-run-spinner" title="生成中" aria-label="生成中" />;
          }
          if (rowStatus === 'bg_tasks') {
            /* 与 Desktop .conversation-tab-task-icon 同一个时钟：circle r=9 + 时针分针 */
            return (
              <svg
                className="inbox-bg-task"
                width="14"
                height="14"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
                role="img"
                aria-label="有未完成后台任务"
              >
                <title>有未完成后台任务</title>
                <circle cx="12" cy="12" r="9" />
                <polyline points="12 7 12 12 15 14" />
              </svg>
            );
          }
          if (rowStatus === 'unread') {
            return (
              <span className="inbox-unread-check" title="新回复" aria-label="新回复">
                ✓
              </span>
            );
          }
          return null;
        })()}
      </div>
      <div className="conversation-meta">
        {formatUserDateTime(conv.updated_at, timeZone, {
          month: 'short',
          day: 'numeric',
          hour: '2-digit',
          minute: '2-digit',
        })}
        {isDeleting ? (
          <span
            className="conversation-deleting-badge"
            data-conv-deleting-badge="true"
            title={conv.deletion_error || '后台正在清理草稿并完成删除'}
          >
            <span>删除中</span>
            <button
              type="button"
              className="conversation-deleting-retry-btn"
              aria-label="重试删除对话"
              onClick={(ev) => {
                ev.stopPropagation();
                void handleDeleteConversation(ev, conv.id);
              }}
            >
              重试
            </button>
          </span>
        ) : null}
        {unconfirmedArchiveIds.has(String(conv.id)) ? (
          <span className="conversation-archive-unconfirmed" data-archive-unconfirmed-badge="true">
            <span>结果未知</span>
            {onCheckUnknownArchiveOp || onRefreshArchives ? (
              <button
                type="button"
                className="conversation-archive-reconcile-btn"
                aria-label="查询归档操作状态"
                onClick={(ev) => {
                  ev.stopPropagation();
                  if (onCheckUnknownArchiveOpRef.current) {
                    void onCheckUnknownArchiveOpRef.current(conv.id);
                  } else {
                    void onRefreshArchivesRef.current?.();
                  }
                }}
              >
                查询状态
              </button>
            ) : null}
            {onDismissUnknownArchiveOp ? (
              <button
                type="button"
                className="conversation-archive-reconcile-btn"
                aria-label="忽略未知状态提示"
                title="仅隐藏提示，不会取消先前发出的请求，旧操作仍可能在服务端稍后执行"
                onClick={(ev) => {
                  ev.stopPropagation();
                  onDismissUnknownArchiveOpRef.current?.(conv.id);
                }}
              >
                忽略
              </button>
            ) : null}
          </span>
        ) : null}
      </div>
      {archived ? (
        onSetConversationArchived && !unconfirmedArchiveIds.has(String(conv.id)) ? (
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
        ) : null
      ) : (
        <>
          {onContinueConversation ? (
            <span className="conversation-item-action-slot conversation-item-action-slot--continue">
              <UsageHoverTooltip
                content="在新对话续聊"
                placement="below"
                align="end"
                showDelayMs={CONVERSATION_ACTION_TOOLTIP_DELAY_MS}
                className="conversation-item-action-tooltip-trigger"
                panelClassName="conversation-list-icon-tooltip-panel"
              >
                <button
                  type="button"
                  className="continue-button"
                  aria-label="在新对话续聊"
                  onClick={(e) => {
                    e.stopPropagation();
                    try { onContinueConversation(conv); } catch (err) {
                      console.error('[continue conv]', err);
                    }
                  }}
                >
                  <GitBranch size={15} strokeWidth={2} />
                </button>
              </UsageHoverTooltip>
            </span>
          ) : null}
          {canArchive && onSetConversationArchived && !unconfirmedArchiveIds.has(String(conv.id)) ? (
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
          ) : null}
          <span className="conversation-item-action-slot conversation-item-action-slot--delete">
            <UsageHoverTooltip
              content={isDeleting ? '重试删除' : '删除'}
              placement="below"
              align="end"
              showDelayMs={CONVERSATION_ACTION_TOOLTIP_DELAY_MS}
              className="conversation-item-action-tooltip-trigger"
              panelClassName="conversation-list-icon-tooltip-panel"
            >
              <button
                type="button"
                className="delete-button"
                aria-label={isDeleting ? '重试删除对话' : '删除对话'}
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
  };

  const effectiveSyncedArchivedIds = syncedArchivedIds || archivedIds;

  const sidebarConversations = useMemo(
    () =>
      legacyPendingIds && legacyPendingIds.size > 0
        ? conversations.filter((c) => !legacyPendingIds.has(String(c.id)))
        : conversations,
    [conversations, legacyPendingIds],
  );

  const legacyPendingConversations = useMemo(
    () =>
      legacyPendingIds && legacyPendingIds.size > 0
        ? filterAndSortArchivedByUpdatedAtDesc(conversations, legacyPendingIds, userInstantEpoch)
        : EMPTY_ARRAY,
    [conversations, legacyPendingIds],
  );

  /** 归档退场动画播放期间暂留活跃列表，避免乐观更新立刻卸载行打断淡出动画 */
  const displayArchivedIds = useMemo(() => {
    if (!archivingOutId || !effectiveSyncedArchivedIds.has(archivingOutId)) {
      return effectiveSyncedArchivedIds;
    }
    const next = new Set(effectiveSyncedArchivedIds);
    next.delete(archivingOutId);
    return next;
  }, [effectiveSyncedArchivedIds, archivingOutId]);

  const archivedConversationsSorted = useMemo(
    () => filterAndSortArchivedByUpdatedAtDesc(sidebarConversations, effectiveSyncedArchivedIds, userInstantEpoch),
    [sidebarConversations, effectiveSyncedArchivedIds],
  );

  /** 账户菜单「已归档对话」一次性请求：绑定账号身份、消费后立即清除，切号或能力延迟就绪绝不重放 */
  useEffect(() => {
    if (!expandArchivedRequest || !expandArchivedRequest.id) return;
    const reqId = expandArchivedRequest.id;
    if (lastConsumedExpandIdRef.current === reqId) return;
    lastConsumedExpandIdRef.current = reqId;
    onConsumeExpandArchivedRequestRef.current?.(reqId);
    if (!accountKey || expandArchivedRequest.accountKey !== accountKey) return;
    if (!canOpenArchivedView) return;
    setListView('archived');
    void onRefreshArchivesRef.current?.();
  }, [expandArchivedRequest, accountKey, canOpenArchivedView, setListView]);

  /** 切换主栏 / 已归档时回到列表顶部，避免保留旧滚动位置 */
  useEffect(() => {
    scrollParentRef.current?.scrollTo({ top: 0, behavior: 'auto' });
  }, [listView]);

  const sidebarListRows = useMemo(
    () =>
      buildSidebarRows({
        projects,
        conversations: sidebarConversations,
        archivedIds: displayArchivedIds,
        expandedProjectIds,
        projectArchivedExpandedIds,
        globalArchivedExpanded,
        foldersByProject,
        expandedFolderIds,
      }),
    [
      projects,
      sidebarConversations,
      displayArchivedIds,
      expandedProjectIds,
      projectArchivedExpandedIds,
      globalArchivedExpanded,
      foldersByProject,
      expandedFolderIds,
    ],
  );

  const archivedFilterRows = useMemo(
    () =>
      archivedConversationsSorted.map((c) => ({
        type: 'conversation',
        key: `archfilt-${c.id}`,
        conv: c,
        archived: true,
        projectId: null,
      })),
    [archivedConversationsSorted],
  );

  const listRows = listView === 'archived' ? archivedFilterRows : sidebarListRows;

  const initialLoadBlocking = loading && conversations.length === 0;

  const virtualizer = useVirtualizer({
    count: initialLoadBlocking ? 0 : listRows.length,
    getScrollElement: () => scrollParentRef.current,
    estimateSize: (i) => estimateRowSize(listRows[i]),
    overscan: 12,
    getItemKey: (index) => {
      const row = listRows[index];
      return row ? row.key : `row-${index}`;
    },
  });

  const renderRow = (row) => {
    if (!row) return null;
    switch (row.type) {
      case 'section-header': {
        const isProjects = row.key === 'sh-projects';
        const isRecent = row.key === 'sh-recent';
        const isDropTarget = isRecent && dropTarget === 'recent';
        return (
          <div
            className={`sidebar-section-header${
              isRecent ? ' sidebar-section-header--droppable' : ''
            }${isDropTarget ? ' sidebar-section-header--drop-active' : ''}`}
            onDragOver={isRecent ? handleRecentSectionDragOver : undefined}
            onDragLeave={isRecent ? handleRecentSectionDragLeave : undefined}
            onDrop={isRecent ? handleRecentSectionDrop : undefined}
          >
            <span className="sidebar-section-header-title">{row.text}</span>
            {isRecent ? <span className="sidebar-section-header-drop-hint">放到这里 = 移出项目</span> : null}
            {isProjects ? (
              <button
                type="button"
                className="sidebar-section-header-create-project"
                onClick={(e) => {
                  e.stopPropagation();
                  openCreateProjectDialog();
                }}
                title="新建 FlowTask 项目"
                aria-label="新建项目"
              >
                <Plus size={14} strokeWidth={2.5} aria-hidden />
              </button>
            ) : null}
          </div>
        );
      }
      case 'empty-hint':
        return <div className="sidebar-empty-hint">{row.text}</div>;
      case 'project-row': {
        const p = row.project;
        const expanded = row.expanded;
        const pid = String(p.id);
        const canExpandTree = Boolean(row.canExpandTree);
        const isDropTarget = dropTarget === `project:${pid}`;
        const isActive =
          activeFlowtaskProjectId != null &&
          String(activeFlowtaskProjectId).trim() === pid;
        return (
          <div
            className={`sidebar-project-row-wrap${
              isDropTarget ? ' sidebar-project-row-wrap--drop-active' : ''
            }${isActive ? ' sidebar-project-row-wrap--active' : ''}`}
            onDragOver={(e) => handleProjectRowDragOver(e, pid)}
            onDragLeave={(e) => handleProjectRowDragLeave(e, pid)}
            onDrop={(e) => handleProjectRowDrop(e, pid)}
          >
            <div
              className={`sidebar-flowtask-icon-slot${
                canExpandTree ? ' sidebar-flowtask-icon-slot--expandable' : ''
              }`}
            >
              {canExpandTree ? (
                <>
                  <button
                    type="button"
                    className="sidebar-flowtask-expand-btn"
                    onClick={(e) => {
                      e.stopPropagation();
                      toggleProjectExpanded(pid);
                      e.currentTarget.blur();
                    }}
                    aria-expanded={expanded}
                    aria-label={expanded ? '收起项目' : '展开项目'}
                    title={expanded ? '收起' : '展开'}
                  >
                    <ChevronRight
                      className={`sidebar-flowtask-caret${expanded ? ' sidebar-flowtask-caret--open' : ''}`}
                      size={14}
                      strokeWidth={2.5}
                      aria-hidden
                    />
                  </button>
                  <div className="sidebar-flowtask-type-icon" aria-hidden>
                    <Folder size={14} strokeWidth={2} />
                  </div>
                </>
              ) : (
                <div className="sidebar-flowtask-type-icon sidebar-flowtask-type-icon--solo" aria-hidden>
                  <Folder size={14} strokeWidth={2} />
                </div>
              )}
            </div>
            <button
              type="button"
              className={`sidebar-project-row sidebar-project-row--main${expanded ? ' sidebar-project-row--expanded' : ''}`}
              onClick={(e) => handleProjectNavigateClick(e, pid)}
              title={p.description || p.name}
            >
              <span className="sidebar-project-row-name">{p.name || '(未命名)'}</span>
              <span className="sidebar-project-row-count">{row.count}</span>
            </button>
            <div className="sidebar-project-row-actions">
              <button
                type="button"
                className="sidebar-project-row-add sidebar-project-row-add--folder"
                onClick={(e) => {
                  e.stopPropagation();
                  openCreateFolderDialog(p);
                }}
                title="在该项目下新建文件夹"
                aria-label="新建文件夹"
              >
                <FolderPlus size={14} strokeWidth={2.5} aria-hidden />
              </button>
              <button
                type="button"
                className="sidebar-project-row-add"
                onClick={(e) => {
                  e.stopPropagation();
                  onNewChat?.({ flowtaskProjectId: pid });
                }}
                title="在该项目下新建对话"
                aria-label="在该项目下新建对话"
              >
                <Plus size={14} strokeWidth={2.5} aria-hidden />
              </button>
            </div>
          </div>
        );
      }
      case 'folder-row': {
        const f = row.folder;
        const fid = String(f.id);
        const pid = String(row.projectId || f.project_id || '');
        const expanded = row.expanded;
        const canExpandTree = Boolean(row.canExpandTree);
        const isDropTarget = dropTarget === `folder:${fid}`;
        const renaming = renamingFolderId === fid;
        const showExpandSwap = canExpandTree && !renaming;
        const indicator = folderDropIndicator;
        const showIndicatorTop =
          !!indicator && indicator.pid === pid && indicator.beforeFid === fid;
        const showIndicatorBottom =
          !!indicator &&
          indicator.pid === pid &&
          indicator.beforeFid === null &&
          row.isLastFolder;
        const isDragSource =
          dragSourceFolderRef.current && dragSourceFolderRef.current.fid === fid;
        return (
          <div
            className={`sidebar-folder-row-wrap${
              isDropTarget ? ' sidebar-folder-row-wrap--drop-active' : ''
            }${renaming ? ' sidebar-folder-row-wrap--renaming' : ''}${
              showIndicatorTop ? ' sidebar-folder-row-wrap--indicator-top' : ''
            }${showIndicatorBottom ? ' sidebar-folder-row-wrap--indicator-bottom' : ''}${
              isDragSource ? ' sidebar-folder-row-wrap--dragging' : ''
            }`}
            draggable={!renaming}
            onDragStart={(e) => handleFolderDragStart(e, f)}
            onDragEnd={handleFolderDragEnd}
            onDragOver={(e) => handleFolderRowDragOver(e, f)}
            onDragLeave={(e) => handleFolderRowDragLeave(e, fid)}
            onDrop={(e) => handleFolderRowDrop(e, f)}
          >
            <div
              className={`sidebar-flowtask-icon-slot${
                showExpandSwap ? ' sidebar-flowtask-icon-slot--expandable' : ''
              }`}
            >
              {showExpandSwap ? (
                <>
                  <button
                    type="button"
                    className="sidebar-flowtask-expand-btn"
                    onClick={(e) => {
                      e.stopPropagation();
                      toggleFolderExpanded(fid);
                      e.currentTarget.blur();
                    }}
                    aria-expanded={expanded}
                    aria-label={expanded ? '收起文件夹' : '展开文件夹'}
                    title={expanded ? '收起' : '展开'}
                  >
                    <ChevronRight
                      className={`sidebar-flowtask-caret${expanded ? ' sidebar-flowtask-caret--open' : ''}`}
                      size={14}
                      strokeWidth={2.5}
                      aria-hidden
                    />
                  </button>
                  <div className="sidebar-flowtask-type-icon" aria-hidden>
                    <Folder size={14} strokeWidth={2} />
                  </div>
                </>
              ) : (
                <div className="sidebar-flowtask-type-icon sidebar-flowtask-type-icon--solo" aria-hidden>
                  <Folder size={14} strokeWidth={2} />
                </div>
              )}
            </div>
            {renaming ? (
              <div className="sidebar-folder-row sidebar-folder-row--editing">
                <input
                  type="text"
                  className="sidebar-folder-row-rename-input"
                  autoFocus
                  value={renamingFolderDraft}
                  maxLength={80}
                  onChange={(e) => setRenamingFolderDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault();
                      e.stopPropagation();
                      commitRenameFolder(f);
                    } else if (e.key === 'Escape') {
                      e.preventDefault();
                      e.stopPropagation();
                      cancelRenameFolder();
                    }
                  }}
                  onBlur={() => commitRenameFolder(f)}
                  onClick={(e) => e.stopPropagation()}
                  aria-label="重命名文件夹"
                />
              </div>
            ) : (
              <button
                type="button"
                className="sidebar-folder-row sidebar-folder-row--main"
                onClick={(e) => {
                  e.stopPropagation();
                  toggleFolderExpanded(fid);
                }}
                onDoubleClick={(e) => {
                  e.stopPropagation();
                  beginRenameFolder(f);
                }}
                title={f.name || '(未命名)'}
              >
                <span className="sidebar-folder-row-name">{f.name || '(未命名)'}</span>
                <span className="sidebar-folder-row-count">{row.count}</span>
              </button>
            )}
            {!renaming ? (
              <div className="sidebar-folder-row-actions">
                <button
                  type="button"
                  className="sidebar-folder-row-action"
                  onClick={(e) => {
                    e.stopPropagation();
                    beginRenameFolder(f);
                  }}
                  title="重命名"
                  aria-label="重命名文件夹"
                >
                  <Pencil size={13} strokeWidth={2} aria-hidden />
                </button>
                <button
                  type="button"
                  className="sidebar-folder-row-action sidebar-folder-row-action--danger"
                  onClick={(e) => {
                    e.stopPropagation();
                    handleDeleteFolder(f);
                  }}
                  title="删除文件夹"
                  aria-label="删除文件夹"
                >
                  <Trash2 size={13} strokeWidth={2} aria-hidden />
                </button>
                <button
                  type="button"
                  className="sidebar-folder-row-action sidebar-folder-row-action--primary"
                  onClick={(e) => {
                    e.stopPropagation();
                    onNewChat?.({
                      flowtaskProjectId: String(f.project_id || row.projectId || ''),
                      flowtaskFolderId: fid,
                    });
                  }}
                  title="在该文件夹下新建对话"
                  aria-label="在该文件夹下新建对话"
                >
                  <Plus size={14} strokeWidth={2.5} aria-hidden />
                </button>
              </div>
            ) : null}
          </div>
        );
      }
      case 'project-archived-toggle': {
        const expanded = row.expanded;
        return (
          <button
            type="button"
            className="sidebar-project-archived-toggle"
            onClick={() => toggleProjectArchivedExpanded(String(row.projectId))}
            aria-expanded={expanded}
          >
            <ChevronRight
              className={`sidebar-project-archived-toggle-caret${expanded ? ' sidebar-project-archived-toggle-caret--open' : ''}`}
              size={12}
              strokeWidth={2.5}
              aria-hidden
            />
            <Archive size={12} strokeWidth={2} aria-hidden />
            <span>已归档</span>
            <span className="sidebar-project-archived-toggle-count">· {row.count}</span>
          </button>
        );
      }
      case 'global-archived-toggle': {
        const expanded = row.expanded;
        return (
          <button
            type="button"
            className="sidebar-global-archived-toggle"
            onClick={toggleGlobalArchivedExpanded}
            aria-expanded={expanded}
          >
            <ChevronRight
              className={`sidebar-global-archived-toggle-caret${expanded ? ' sidebar-global-archived-toggle-caret--open' : ''}`}
              size={14}
              strokeWidth={2.5}
              aria-hidden
            />
            <Archive size={14} strokeWidth={2} aria-hidden />
            <span>已归档</span>
            <span className="sidebar-global-archived-toggle-count">· {row.count}</span>
          </button>
        );
      }
      case 'conversation': {
        const conv = row.conv;
        const archived = row.archived;
        const archivingOut = !archived && String(conv.id) === archivingOutId;
        const unarchiveIn = !archived && unarchiveInIds.has(String(conv.id));
        const indented = !!row.projectId;
        const depth = typeof row.depth === 'number' ? row.depth : indented ? 1 : 0;
        return renderConversationRow(conv, {
          archived,
          archivingOut,
          unarchiveIn,
          indented,
          depth,
        });
      }
      default:
        return null;
    }
  };

  let listBody = null;
  if (initialLoadBlocking) {
    listBody = <div className="loading">加载中...</div>;
  } else if (listRows.length === 0) {
    if (listView === 'archived') {
      listBody =
        legacyPendingConversations.length > 0 ? null : (
          <div className="empty">暂无已归档对话</div>
        );
    } else if (legacyPendingConversations.length === 0) {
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
          const row = listRows[vi.index];
          if (!row) return null;
          let extraRowClass = '';
          if (row.type === 'conversation') {
            const conv = row.conv;
            const archived = row.archived;
            const archivingOut = !archived && String(conv.id) === archivingOutId;
            const unarchiveIn = !archived && unarchiveInIds.has(String(conv.id));
            if (archivingOut) extraRowClass += ' conversation-list-virtual-row--archiving-out';
            if (unarchiveIn) extraRowClass += ' conversation-list-virtual-row--unarchive-in';
          }
          return (
            <div
              key={String(vi.key)}
              className={`conversation-list-virtual-row conversation-list-virtual-row--${row.type}${extraRowClass}`}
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
              {renderRow(row)}
            </div>
          );
        })}
      </div>
    );
  }

  return (
    <div className="conversation-list">
      <div className="conversation-list-header">
        <button
          className="new-chat-button"
          onClick={(e) => {
            if (e.metaKey || e.ctrlKey) {
              e.preventDefault();
              openNewChatInNewBrowserTab();
              return;
            }
            onNewChat?.(e);
          }}
        >
          + 新对话
        </button>
      </div>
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
            <span className="conversation-list-archived-bar-suffix">{archivedConversationsSorted.length}</span>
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
      <div
        ref={scrollParentRef}
        className="conversation-list-content"
        onScroll={handleConversationListScroll}
      >
        {projectsError && listView === 'active' ? (
          <div className="sidebar-projects-error" role="status">
            FlowTask 项目暂不可用
          </div>
        ) : null}
        {archiveError ? (
          <div
            className="sidebar-projects-error"
            role="alert"
            onClick={() => onClearArchiveError?.()}
            title="点击关闭提示"
            style={{ cursor: onClearArchiveError ? 'pointer' : undefined }}
          >
            {archiveError}
          </div>
        ) : null}
        {listBody}
        {legacyPendingConversations.length > 0 && listView === 'active' ? (
          <button
            type="button"
            className="sidebar-legacy-archive-entry"
            data-legacy-archive-entry="true"
            onClick={() => {
              setListView('archived');
              void onRefreshArchivesRef.current?.();
            }}
          >
            <span className="sidebar-legacy-archive-entry-label">
              本机旧归档待处理（{legacyPendingConversations.length}）
            </span>
            <span className="sidebar-legacy-archive-entry-cta">去已归档查看</span>
          </button>
        ) : null}
        {legacyPendingConversations.length > 0 && listView === 'archived' ? (
          <section
            className="sidebar-legacy-archive-panel"
            role="region"
            aria-label="本机旧归档（未同步）"
            data-legacy-archive-panel="true"
          >
            <div className="sidebar-legacy-archive-header">
              <span>本机旧归档（未同步 · {legacyPendingConversations.length}）</span>
            </div>
            <p className="sidebar-legacy-archive-hint">
              以下对话仅记录在此浏览器旧版归档中，无法确认其他设备是否已恢复，不会自动同步。
            </p>
            {(onSyncAllLegacyArchives || onDismissAllLegacyArchives) ? (
              <div className="sidebar-legacy-archive-batch">
                {onSyncAllLegacyArchives ? (
                  <button
                    type="button"
                    className="sidebar-legacy-archive-btn sidebar-legacy-archive-btn--primary"
                    onClick={() => {
                      setLegacySyncAllConfirmState({ accountKey, open: true });
                    }}
                  >
                    全部同步到账号
                  </button>
                ) : null}
                {onDismissAllLegacyArchives ? (
                  <button
                    type="button"
                    className="sidebar-legacy-archive-btn"
                    onClick={() => {
                      setLegacySyncAllConfirmState({ accountKey, open: false });
                      onDismissAllLegacyArchives();
                    }}
                  >
                    全部仅在此浏览器恢复到列表
                  </button>
                ) : null}
              </div>
            ) : null}
            {legacySyncAllConfirmOpen && onSyncAllLegacyArchives ? (
              <div
                className="sidebar-legacy-archive-confirm"
                role="alertdialog"
                aria-label="确认全部同步到账号"
                data-legacy-sync-all-confirm="true"
              >
                <p className="sidebar-legacy-archive-confirm-text">
                  全部同步到账号可能会把你在其他设备已恢复的对话重新归档，确认将这 {legacyPendingConversations.length} 条本机旧归档全部同步到账号？
                </p>
                <div className="sidebar-legacy-archive-batch">
                  <button
                    type="button"
                    className="sidebar-legacy-archive-btn sidebar-legacy-archive-btn--danger"
                    onClick={() => {
                      setLegacySyncAllConfirmState({ accountKey, open: false });
                      void onSyncAllLegacyArchives();
                    }}
                  >
                    确认全部同步到账号
                  </button>
                  <button
                    type="button"
                    className="sidebar-legacy-archive-btn"
                    onClick={() => {
                      setLegacySyncAllConfirmState({ accountKey, open: false });
                    }}
                  >
                    取消
                  </button>
                </div>
              </div>
            ) : null}
            <div className="sidebar-legacy-archive-list">
              {legacyPendingConversations.map((conv) => (
                <div
                  key={`legacy-${conv.id}`}
                  className="sidebar-legacy-archive-item"
                  data-legacy-conv-id={String(conv.id)}
                >
                  <button
                    type="button"
                    className="sidebar-legacy-archive-title"
                    onClick={(e) => handleConversationClick(e, conv.id)}
                    title={conv.title || '新对话'}
                  >
                    {conv.title || '新对话'}
                  </button>
                  <div className="sidebar-legacy-archive-actions">
                    {onSyncLegacyArchive ? (
                      <button
                        type="button"
                        className="sidebar-legacy-archive-btn sidebar-legacy-archive-btn--primary"
                        onClick={() => { void onSyncLegacyArchive(conv.id); }}
                        aria-label={`同步归档 ${conv.title || conv.id}`}
                      >
                        同步归档
                      </button>
                    ) : null}
                    {onDismissLegacyArchive ? (
                      <button
                        type="button"
                        className="sidebar-legacy-archive-btn"
                        onClick={() => { onDismissLegacyArchive(conv.id); }}
                        aria-label={`仅在此浏览器恢复到列表 ${conv.title || conv.id}`}
                      >
                        仅在此浏览器恢复到列表
                      </button>
                    ) : null}
                  </div>
                </div>
              ))}
            </div>
          </section>
        ) : null}
      </div>
      <FlowtaskCreateProjectModal
        open={createProjectDialogOpen}
        onClose={closeCreateProjectDialog}
        onCreated={handleProjectCreated}
        getAuthHeaders={getAuthHeaders}
      />
      <FlowtaskCreateFolderModal
        open={Boolean(createFolderTarget)}
        projectId={createFolderTarget?.id || null}
        projectName={createFolderTarget?.name || ''}
        onClose={closeCreateFolderDialog}
        onCreated={handleFolderCreated}
        getAuthHeaders={getAuthHeaders}
      />
      {rowContextMenu && typeof document !== 'undefined'
        ? createPortal(
            <div
              ref={rowContextMenuRef}
              className="tool-card-context-menu"
              style={{ left: rowContextMenu.x, top: rowContextMenu.y }}
              role="menu"
              aria-label="对话菜单"
            >
              {!rowContextMenu.archived &&
              onMarkConversationUnread &&
              !chatV2UnreadByConv[rowContextMenu.conv.id] &&
              !chatV2RunningByConv[rowContextMenu.conv.id] ? (
                <button
                  type="button"
                  role="menuitem"
                  className="tool-card-context-menu-item"
                  onClick={() => {
                    const id = rowContextMenu.conv.id;
                    setRowContextMenu(null);
                    void onMarkConversationUnread(id);
                  }}
                >
                  <Mail size={14} strokeWidth={2} aria-hidden style={{ marginRight: 8, flexShrink: 0 }} />
                  标为未读
                </button>
              ) : null}
              {!rowContextMenu.archived && onContinueConversation ? (
                <button
                  type="button"
                  role="menuitem"
                  className="tool-card-context-menu-item"
                  onClick={() => {
                    const target = rowContextMenu.conv;
                    setRowContextMenu(null);
                    try { onContinueConversation(target); } catch (err) {
                      console.error('[continue conv]', err);
                    }
                  }}
                >
                  <GitBranch size={14} strokeWidth={2} aria-hidden style={{ marginRight: 8, flexShrink: 0 }} />
                  在新对话续聊
                </button>
              ) : null}
              {rowContextMenu.archived ? (
                onSetConversationArchived ? (
                  <button
                    type="button"
                    role="menuitem"
                    className="tool-card-context-menu-item"
                    onClick={(e) => {
                      const id = rowContextMenu.conv.id;
                      setRowContextMenu(null);
                      handleUnarchiveConversation(e, id);
                    }}
                  >
                    <ArchiveRestore size={14} strokeWidth={2} aria-hidden style={{ marginRight: 8, flexShrink: 0 }} />
                    取消归档
                  </button>
                ) : null
              ) : (
                <>
                  {canArchive && onSetConversationArchived && !unconfirmedArchiveIds.has(String(rowContextMenu.conv.id)) ? (
                    <button
                      type="button"
                      role="menuitem"
                      className="tool-card-context-menu-item"
                      onClick={(e) => {
                        const id = rowContextMenu.conv.id;
                        setRowContextMenu(null);
                        handleArchiveConversation(e, id);
                      }}
                    >
                      <Archive size={14} strokeWidth={2} aria-hidden style={{ marginRight: 8, flexShrink: 0 }} />
                      归档
                    </button>
                  ) : null}
                  <button
                    type="button"
                    role="menuitem"
                    className="tool-card-context-menu-item"
                    onClick={(e) => {
                      const id = rowContextMenu.conv.id;
                      setRowContextMenu(null);
                      void handleDeleteConversation(e, id);
                    }}
                  >
                    <Trash2 size={14} strokeWidth={2} aria-hidden style={{ marginRight: 8, flexShrink: 0 }} />
                    删除
                  </button>
                </>
              )}
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}

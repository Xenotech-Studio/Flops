import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Folder, FolderPlus, MessageSquare, Plus, Search } from 'lucide-react';
import { decryptConvListTitles } from '../utils/convTitleDecrypt.js';
import { formatUserDateTime, userInstantEpoch } from '../utils/userTime.js';
import { sortByUpdatedAtDesc } from '../utils/conversationTimeSort.js';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import FlowtaskCreateFolderModal from './FlowtaskCreateFolderModal.jsx';
import FlowtaskProjectGraphPanel from './FlowtaskProjectGraphPanel.jsx';
import './FlowtaskProjectDetailPage.css';

const API_BASE = '/api';
const EMPTY_ARCHIVED_IDS = new Set();

function openConversationInNewTab(conversationId) {
  const id = encodeURIComponent(String(conversationId ?? '').trim());
  if (!id) return;
  window.open(`/c/${id}`, '_blank', 'noopener,noreferrer');
}

/** 渲染单个对话条目（在分组列表与未分组列表之间复用） */
function renderConversationListItem(c, handleConvClick, timeZone, archivedIds) {
  const id = String(c.id);
  const arch = Boolean(archivedIds && archivedIds.has(id));
  return (
    <li key={id}>
      <button
        type="button"
        className={`flowtask-project-detail-conv-item${arch ? ' flowtask-project-detail-conv-item--archived' : ''}`}
        onClick={(e) => handleConvClick(e, c.id)}
      >
        <MessageSquare size={16} strokeWidth={2} aria-hidden className="flowtask-project-detail-conv-icon" />
        <span className="flowtask-project-detail-conv-title">{c.title || '新对话'}</span>
        {arch ? <span className="flowtask-project-detail-conv-arch">已归档</span> : null}
        <span className="flowtask-project-detail-conv-time">
          {c.updated_at
            ? formatUserDateTime(c.updated_at, timeZone, {
                month: 'short',
                day: 'numeric',
                hour: '2-digit',
                minute: '2-digit',
              })
            : ''}
        </span>
      </button>
    </li>
  );
}

/**
 * FlowTask 项目详情主区：展示项目信息与本项目下的 Flops 对话入口。
 *
 * @param {{ projectId: string, getAuthHeaders: () => Record<string,string>, onNewChat?: (opts: { flowtaskProjectId?: string|null, flowtaskFolderId?: string|null }) => void }} props
 */
export default function FlowtaskProjectDetailPage({
  projectId,
  getAuthHeaders,
  onNewChat,
  archivedIds = EMPTY_ARCHIVED_IDS,
}) {
  const navigate = useNavigate();
  const { timeZone } = useDisplaySettings();
  const rootRef = useRef(null);
  const headerRef = useRef(null);
  const [project, setProject] = useState(null);
  const [conversations, setConversations] = useState([]);
  const [folders, setFolders] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  /** @type {'conversations' | 'graph' | 'info'} */
  const [activeTab, setActiveTab] = useState(() => {
    try { const v = localStorage.getItem('flops:project-detail-tab'); if (v === 'conversations' || v === 'graph' || v === 'info') return v; } catch {}
    return 'conversations';
  });
  const [convSearch, setConvSearch] = useState('');
  const [createFolderOpen, setCreateFolderOpen] = useState(false);
  /**
   * 对话列表内「按文件夹」筛选：null = 默认（未归文件夹），否则为 folder id。
   * 仅当本项目存在至少一个子文件夹时显示 Tab 行。
   */
  const [activeFolderScopeId, setActiveFolderScopeId] = useState(null);

  // header 绝对悬挂，body 用 --ft-header-height 留白避让；对话 tab 的 sticky 也据此吸在
  // header 底边。CSS 里的 --ft-header-height 含 tab pill 行高的 38px 估算，与真实渲染高度
  // 有 δ 像素差，会让 header 盖住 sticky 顶部一截。实测 header.offsetHeight 像素精确回填，
  // 消除 δ；ResizeObserver 跟随 tabs 出现/字体/缩放等高度变化。
  useLayoutEffect(() => {
    const root = rootRef.current;
    const header = headerRef.current;
    if (!root || !header || typeof ResizeObserver === 'undefined') return undefined;
    const apply = () => {
      root.style.setProperty('--ft-header-height', `${header.offsetHeight}px`);
    };
    apply();
    const ro = new ResizeObserver(apply);
    ro.observe(header);
    return () => ro.disconnect();
  }, []);

  const load = useCallback(async () => {
    const pid = String(projectId || '').trim();
    if (!pid) return;
    setLoading(true);
    setError(null);
    try {
      const headers = getAuthHeaders();
      const [pRes, cRes, fRes] = await Promise.all([
        fetch(`${API_BASE}/flowtask/projects/${encodeURIComponent(pid)}`, { headers }),
        fetch(`${API_BASE}/conversations?flowtask_project_id=${encodeURIComponent(pid)}`, { headers }),
        fetch(`${API_BASE}/flowtask/projects/${encodeURIComponent(pid)}/folders`, { headers }),
      ]);
      if (!pRes.ok) {
        let detail = `HTTP ${pRes.status}`;
        try {
          const j = await pRes.json();
          if (j?.detail) detail = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail);
        } catch {
          /* ignore */
        }
        throw new Error(detail);
      }
      const pJson = await pRes.json();
      const cJson = cRes.ok ? await cRes.json() : [];
      let fList = [];
      if (fRes.ok) {
        try {
          const fJson = await fRes.json();
          fList = Array.isArray(fJson?.folders) ? fJson.folders : [];
        } catch {
          fList = [];
        }
      }
      setProject(pJson.project || null);
      // 加密对话本地解 title（同 ConversationList 路径）。明文对话原样返回。
      setConversations(decryptConvListTitles(Array.isArray(cJson) ? cJson : []));
      setFolders(fList);
    } catch (e) {
      setError(e?.message || String(e));
      setProject(null);
      setConversations([]);
      setFolders([]);
    } finally {
      setLoading(false);
    }
  }, [projectId, getAuthHeaders]);

  useEffect(() => {
    void load();
  }, [load]);

  /** 切换项目时清理搜索状态，Tab 偏好跨项目保留 */
  useEffect(() => {
    setConvSearch('');
    setActiveFolderScopeId(null);
  }, [projectId]);

  /** Tab 偏好写入 localStorage，所有 Project 共享 */
  useEffect(() => {
    try { localStorage.setItem('flops:project-detail-tab', activeTab); } catch {}
  }, [activeTab]);

  /** 当前选中的文件夹被删或列表变化导致 id 不存在时，回到「默认」 */
  useEffect(() => {
    if (activeFolderScopeId == null) return;
    const ok = folders.some((f) => String(f.id) === activeFolderScopeId);
    if (!ok) setActiveFolderScopeId(null);
  }, [folders, activeFolderScopeId]);

  useEffect(() => {
    const onRefresh = () => void load();
    window.addEventListener('conversation-changed', onRefresh);
    window.addEventListener('conversation-updated', onRefresh);
    window.addEventListener('flowtask-projects-changed', onRefresh);
    window.addEventListener('flowtask-folders-changed', onRefresh);
    return () => {
      window.removeEventListener('conversation-changed', onRefresh);
      window.removeEventListener('conversation-updated', onRefresh);
      window.removeEventListener('flowtask-projects-changed', onRefresh);
      window.removeEventListener('flowtask-folders-changed', onRefresh);
    };
  }, [load]);

  const sortedConversations = useMemo(
    () => sortByUpdatedAtDesc(conversations, userInstantEpoch),
    [conversations],
  );

  const filteredConversations = useMemo(() => {
    const q = convSearch.trim().toLowerCase();
    if (!q) return sortedConversations;
    return sortedConversations.filter((c) => {
      const label = String(c.title || '新对话').toLowerCase();
      return label.includes(q) || String(c.id).toLowerCase().includes(q);
    });
  }, [sortedConversations, convSearch]);

  /** 把（已搜索过的）会话按 folder 分组：[{folder|null, conversations: []}] */
  const groupedConversations = useMemo(() => {
    const byFolder = new Map(); // folderId -> conv[]
    const ungrouped = [];
    for (const c of filteredConversations) {
      const fid = typeof c?.flowtask_folder_id === 'string' && c.flowtask_folder_id.trim()
        ? c.flowtask_folder_id.trim()
        : null;
      if (fid) {
        if (!byFolder.has(fid)) byFolder.set(fid, []);
        byFolder.get(fid).push(c);
      } else {
        ungrouped.push(c);
      }
    }
    const groups = folders.map((f) => ({
      folder: f,
      conversations: byFolder.get(String(f.id)) || [],
    }));
    return { groups, ungrouped };
  }, [filteredConversations, folders]);

  const folderTabCounts = useMemo(() => {
    const byFolderId = new Map(
      groupedConversations.groups.map((g) => [String(g.folder.id), g.conversations.length]),
    );
    return {
      default: groupedConversations.ungrouped.length,
      byFolderId,
    };
  }, [groupedConversations]);

  const activeFolderConversations = useMemo(() => {
    if (activeFolderScopeId == null) return groupedConversations.ungrouped;
    const g = groupedConversations.groups.find(
      (x) => String(x.folder.id) === activeFolderScopeId,
    );
    return g ? g.conversations : [];
  }, [groupedConversations, activeFolderScopeId]);

  const folderTabSelectedValid =
    activeFolderScopeId == null ||
    folders.some((f) => String(f.id) === activeFolderScopeId);

  /**
   * 对话列表渲染分支判定（与下方 JSX 一一对应）。
   * - noConvAndNoFolders：完全空
   * - searchNoMatch：搜索无命中
   * - hasFolders：存在子文件夹 → 显示文件夹胶囊 tab + 分组面板
   * showFolderTabs 与「进入 hasFolders 分支」完全等价（hasFolders ⟹ !noConvAndNoFolders）。
   */
  const hasFolders = folders.length > 0;
  const noConvAndNoFolders = sortedConversations.length === 0 && folders.length === 0;
  const searchNoMatch = filteredConversations.length === 0 && Boolean(convSearch.trim());
  const showFolderTabs = hasFolders && !searchNoMatch;

  const handleConvClick = useCallback(
    (e, id) => {
      if (e.metaKey || e.ctrlKey) {
        e.preventDefault();
        openConversationInNewTab(id);
        return;
      }
      navigate(`/c/${id}`);
    },
    [navigate],
  );

  const handleFolderCreated = useCallback((folder) => {
    if (!folder || !folder.id) return;
    setFolders((prev) => {
      const exists = prev.some((f) => String(f.id) === String(folder.id));
      if (exists) return prev;
      return [...prev, { ...folder, conversation_count: 0 }];
    });
    window.dispatchEvent(
      new CustomEvent('flowtask-folders-changed', { detail: { project_id: String(folder.project_id || projectId || '') } }),
    );
  }, [projectId]);

  const handleNewConvInProject = useCallback(() => {
    const pid = String(projectId || '');
    if (typeof onNewChat === 'function') {
      onNewChat({ flowtaskProjectId: pid, flowtaskFolderId: null });
    } else {
      navigate('/');
    }
  }, [navigate, onNewChat, projectId]);

  const title = project?.name || '项目';
  const desc = typeof project?.description === 'string' ? project.description.trim() : '';
  const archivedProject = Boolean(project?.archived);
  const convCount = typeof project?.conversation_count === 'number' ? project.conversation_count : null;
  const lastEdit = project?.lastediteddatetime;

  return (
    <div ref={rootRef} className={`flowtask-project-detail${activeTab === 'graph' ? ' flowtask-project-detail--graph-immersive' : ''}`}>
      <header ref={headerRef} className="flowtask-project-detail-header">
        {!loading && !error && project ? (
          <nav className="flowtask-project-detail-tabs" aria-label="项目详情切换">
            <div className="flowtask-project-detail-tabs-inner" role="tablist">
              <button
                type="button"
                role="tab"
                id="ft-proj-tab-conversations"
                aria-selected={activeTab === 'conversations'}
                aria-controls="ft-proj-panel-conversations"
                className={`flowtask-project-detail-tab${activeTab === 'conversations' ? ' flowtask-project-detail-tab--active' : ''}`}
                onClick={() => setActiveTab('conversations')}
              >
                对话
              </button>
              <button
                type="button"
                role="tab"
                id="ft-proj-tab-graph"
                aria-selected={activeTab === 'graph'}
                aria-controls="ft-proj-panel-graph"
                className={`flowtask-project-detail-tab${activeTab === 'graph' ? ' flowtask-project-detail-tab--active' : ''}`}
                onClick={() => setActiveTab('graph')}
              >
                任务规划
              </button>
              <button
                type="button"
                role="tab"
                id="ft-proj-tab-info"
                aria-selected={activeTab === 'info'}
                aria-controls="ft-proj-panel-info"
                className={`flowtask-project-detail-tab${activeTab === 'info' ? ' flowtask-project-detail-tab--active' : ''}`}
                onClick={() => setActiveTab('info')}
              >
                基本信息
              </button>
            </div>
          </nav>
        ) : null}
      </header>

      <div className="flowtask-project-detail-body">
        {error ? (
          <div className="flowtask-project-detail-error" role="alert">
            {error}
          </div>
        ) : null}

        {!loading && !error && project ? (
          <>
            <div
              id="ft-proj-panel-graph"
              role="tabpanel"
              aria-labelledby="ft-proj-tab-graph"
              hidden={activeTab !== 'graph'}
              className="flowtask-project-detail-panel flowtask-project-detail-panel--graph"
            >
              {activeTab === 'graph' ? (
                <FlowtaskProjectGraphPanel projectId={String(projectId || '')} />
              ) : null}
            </div>

            <div
              id="ft-proj-panel-info"
              role="tabpanel"
              aria-labelledby="ft-proj-tab-info"
              hidden={activeTab !== 'info'}
              className="flowtask-project-detail-panel"
            >
              <section className="flowtask-project-detail-section flowtask-project-detail-section--panel">
                <dl className="flowtask-project-detail-dl">
                  <dt>项目 ID</dt>
                  <dd className="flowtask-project-detail-mono">{project.id}</dd>
                  {desc ? (
                    <>
                      <dt>描述</dt>
                      <dd>{desc}</dd>
                    </>
                  ) : null}
                  {lastEdit != null && String(lastEdit).trim() ? (
                    <>
                      <dt>最近编辑</dt>
                      <dd>{String(lastEdit)}</dd>
                    </>
                  ) : null}
                  {Array.isArray(project.users) && project.users.length > 0 ? (
                    <>
                      <dt>成员</dt>
                      <dd className="flowtask-project-detail-mono">{project.users.join(', ')}</dd>
                    </>
                  ) : null}
                  {convCount != null ? (
                    <>
                      <dt>Flops 对话（反向索引）</dt>
                      <dd>{convCount}</dd>
                    </>
                  ) : null}
                </dl>
              </section>
            </div>

            <div
              id="ft-proj-panel-conversations"
              role="tabpanel"
              aria-labelledby="ft-proj-tab-conversations"
              hidden={activeTab !== 'conversations'}
              className="flowtask-project-detail-panel"
            >
              <div className="flowtask-project-detail-conv-inner">
                <div className="flowtask-project-detail-conv-page-head">
                  <div className="flowtask-project-detail-header-main">
                    <Folder size={22} strokeWidth={2} aria-hidden className="flowtask-project-detail-title-icon" />
                    <div className="flowtask-project-detail-title-block">
                      <h1 className="flowtask-project-detail-title">{title}</h1>
                      {archivedProject ? (
                        <span className="flowtask-project-detail-badge flowtask-project-detail-badge--muted">FlowTask 已归档</span>
                      ) : null}
                    </div>
                  </div>
                </div>
                <div className="flowtask-project-detail-conv-sticky">
                  <div className="flowtask-project-detail-conv-toolbar">
                    <label className="flowtask-project-detail-conv-search">
                      <Search size={18} strokeWidth={2} aria-hidden className="flowtask-project-detail-conv-search-icon" />
                      <input
                        type="search"
                        value={convSearch}
                        onChange={(e) => setConvSearch(e.target.value)}
                        placeholder="搜索对话…"
                        className="flowtask-project-detail-conv-search-input"
                        autoComplete="off"
                        spellCheck={false}
                      />
                    </label>
                    <button
                      type="button"
                      className="flowtask-project-detail-conv-toolbar-btn"
                      onClick={handleNewConvInProject}
                      title="在项目根下新建对话"
                    >
                      <Plus size={16} strokeWidth={2.5} aria-hidden />
                      <span>新建对话</span>
                    </button>
                    <button
                      type="button"
                      className="flowtask-project-detail-conv-toolbar-btn"
                      onClick={() => setCreateFolderOpen(true)}
                      title="新建文件夹"
                    >
                      <FolderPlus size={16} strokeWidth={2} aria-hidden />
                      <span>新建文件夹</span>
                    </button>
                  </div>
                  {showFolderTabs ? (
                    <nav
                      className="flowtask-project-detail-folder-tabs"
                      aria-label="按文件夹筛选对话"
                    >
                      <div
                        className="flowtask-project-detail-folder-tabs-inner"
                        role="tablist"
                        onWheel={(e) => {
                          if (e.deltaY === 0) return;
                          // 触控板双指横滚时保留原生行为，只接管纵向滚轮
                          if (Math.abs(e.deltaY) <= Math.abs(e.deltaX)) return;
                          e.currentTarget.scrollLeft += e.deltaY;
                          e.preventDefault();
                        }}
                      >
                        <button
                          type="button"
                          role="tab"
                          id="ft-proj-folder-tab-default"
                          aria-selected={activeFolderScopeId == null}
                          aria-controls="ft-proj-folder-panel"
                          className={`flowtask-project-detail-folder-tab${
                            activeFolderScopeId == null ? ' flowtask-project-detail-folder-tab--active' : ''
                          }`}
                          onClick={() => setActiveFolderScopeId(null)}
                        >
                          默认
                          <span className="flowtask-project-detail-folder-tab-count">
                            {folderTabCounts.default}
                          </span>
                        </button>
                        {folders.map((f) => {
                          const fid = String(f.id);
                          const cnt = folderTabCounts.byFolderId.get(fid) ?? 0;
                          return (
                            <button
                              key={fid}
                              type="button"
                              role="tab"
                              id={`ft-proj-folder-tab-${fid}`}
                              aria-selected={activeFolderScopeId === fid}
                              aria-controls="ft-proj-folder-panel"
                              className={`flowtask-project-detail-folder-tab${
                                activeFolderScopeId === fid ? ' flowtask-project-detail-folder-tab--active' : ''
                              }`}
                              onClick={() => setActiveFolderScopeId(fid)}
                              title={f.name || '(未命名)'}
                            >
                              <span className="flowtask-project-detail-folder-tab-label">
                                {f.name || '(未命名)'}
                              </span>
                              <span className="flowtask-project-detail-folder-tab-count">{cnt}</span>
                            </button>
                          );
                        })}
                      </div>
                    </nav>
                  ) : null}
                </div>
                <section className="flowtask-project-detail-section flowtask-project-detail-section--panel">
                  {noConvAndNoFolders ? (
                    <p className="flowtask-project-detail-empty">
                      暂无归属本项目的对话。可在侧栏展开项目后拖动会话移入，或新建文件夹来分类。
                    </p>
                  ) : searchNoMatch ? (
                    <p className="flowtask-project-detail-empty">没有与「{convSearch.trim()}」匹配的对话。</p>
                  ) : hasFolders ? (
                    <div
                      id="ft-proj-folder-panel"
                      role="tabpanel"
                      aria-labelledby={
                        activeFolderScopeId == null
                          ? 'ft-proj-folder-tab-default'
                          : `ft-proj-folder-tab-${activeFolderScopeId}`
                      }
                      className="flowtask-project-detail-folder-panel"
                    >
                      {activeFolderScopeId == null ? (
                        <>
                          {activeFolderConversations.length === 0 ? (
                            <p className="flowtask-project-detail-folder-empty">
                              {convSearch.trim()
                                ? '没有匹配的对话'
                                : '暂无未分组的对话（可拖入侧栏，或使用上方「新建对话」）'}
                            </p>
                          ) : (
                            <ul className="flowtask-project-detail-conv-list">
                              {activeFolderConversations.map((c) =>
                                renderConversationListItem(c, handleConvClick, timeZone, archivedIds),
                              )}
                            </ul>
                          )}
                        </>
                      ) : folderTabSelectedValid ? (
                        <>
                          {activeFolderConversations.length === 0 ? (
                            <p className="flowtask-project-detail-folder-empty">
                              {convSearch.trim()
                                ? '没有匹配的对话'
                                : '空文件夹（可将会话拖入侧栏该文件夹，或在侧栏文件夹行新建对话）'}
                            </p>
                          ) : (
                            <ul className="flowtask-project-detail-conv-list">
                              {activeFolderConversations.map((c) =>
                                renderConversationListItem(c, handleConvClick, timeZone, archivedIds),
                              )}
                            </ul>
                          )}
                        </>
                      ) : (
                        <p className="flowtask-project-detail-folder-empty">文件夹已不存在，请重新选择标签。</p>
                      )}
                    </div>
                  ) : (
                    <ul className="flowtask-project-detail-conv-list">
                      {filteredConversations.map((c) =>
                        renderConversationListItem(c, handleConvClick, timeZone, archivedIds),
                      )}
                    </ul>
                  )}
                </section>
              </div>
            </div>
          </>
        ) : null}

        {loading ? (
          <p className="flowtask-project-detail-loading-hint" aria-live="polite">
            正在加载项目…
          </p>
        ) : null}
      </div>
      <FlowtaskCreateFolderModal
        open={createFolderOpen}
        projectId={String(projectId || '')}
        projectName={project?.name || ''}
        onClose={() => setCreateFolderOpen(false)}
        onCreated={handleFolderCreated}
        getAuthHeaders={getAuthHeaders}
      />
    </div>
  );
}

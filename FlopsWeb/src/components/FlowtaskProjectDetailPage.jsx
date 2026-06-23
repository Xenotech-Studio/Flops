import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Folder, FolderPlus, MessageSquare, Plus, Search } from 'lucide-react';
import { getArchivedConversationIds } from '../utils/conversationArchiveStorage.js';
import { decryptConvListTitles } from '../utils/convTitleDecrypt.js';
import FlowtaskCreateFolderModal from './FlowtaskCreateFolderModal.jsx';
import FlowtaskProjectGraphPanel from './FlowtaskProjectGraphPanel.jsx';
import './FlowtaskProjectDetailPage.css';

const API_BASE = '/api';

function openConversationInNewTab(conversationId) {
  const id = encodeURIComponent(String(conversationId ?? '').trim());
  if (!id) return;
  window.open(`/c/${id}`, '_blank', 'noopener,noreferrer');
}

/** 渲染单个对话条目（在分组列表与未分组列表之间复用） */
function renderConversationListItem(c, handleConvClick) {
  const id = String(c.id);
  const arch = getArchivedConversationIds().has(id);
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
            ? new Date(c.updated_at).toLocaleString('zh-CN', {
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
export default function FlowtaskProjectDetailPage({ projectId, getAuthHeaders, onNewChat }) {
  const navigate = useNavigate();
  const [project, setProject] = useState(null);
  const [conversations, setConversations] = useState([]);
  const [folders, setFolders] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  /** @type {'conversations' | 'graph' | 'info'} */
  const [activeTab, setActiveTab] = useState('conversations');
  const [convSearch, setConvSearch] = useState('');
  const [createFolderOpen, setCreateFolderOpen] = useState(false);
  /**
   * 对话列表内「按文件夹」筛选：null = 默认（未归文件夹），否则为 folder id。
   * 仅当本项目存在至少一个子文件夹时显示 Tab 行。
   */
  const [activeFolderScopeId, setActiveFolderScopeId] = useState(null);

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

  /** 切换项目时回到「对话」Tab，避免沿用上一个项目的 Tab 状态 */
  useEffect(() => {
    setActiveTab('conversations');
    setConvSearch('');
    setActiveFolderScopeId(null);
  }, [projectId]);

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

  const sortedConversations = useMemo(() => {
    const list = [...conversations];
    list.sort((a, b) => {
      const ta = new Date(a.updated_at || 0).getTime();
      const tb = new Date(b.updated_at || 0).getTime();
      return tb - ta;
    });
    return list;
  }, [conversations]);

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
    <div className="flowtask-project-detail">
      <header className="flowtask-project-detail-header">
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
                <section className="flowtask-project-detail-section flowtask-project-detail-section--panel">
                  {sortedConversations.length === 0 && folders.length === 0 ? (
                    <p className="flowtask-project-detail-empty">
                      暂无归属本项目的对话。可在侧栏展开项目后拖动会话移入，或新建文件夹来分类。
                    </p>
                  ) : filteredConversations.length === 0 && convSearch.trim() ? (
                    <p className="flowtask-project-detail-empty">没有与「{convSearch.trim()}」匹配的对话。</p>
                  ) : folders.length > 0 ? (
                    <>
                      <nav
                        className="flowtask-project-detail-folder-tabs"
                        aria-label="按文件夹筛选对话"
                      >
                        <div className="flowtask-project-detail-folder-tabs-inner" role="tablist">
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
                                  renderConversationListItem(c, handleConvClick),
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
                                  renderConversationListItem(c, handleConvClick),
                                )}
                              </ul>
                            )}
                          </>
                        ) : (
                          <p className="flowtask-project-detail-folder-empty">文件夹已不存在，请重新选择标签。</p>
                        )}
                      </div>
                    </>
                  ) : (
                    <ul className="flowtask-project-detail-conv-list">
                      {filteredConversations.map((c) => renderConversationListItem(c, handleConvClick))}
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

import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ArrowLeft, Folder, MessageSquare } from 'lucide-react';
import { getArchivedConversationIds } from '../utils/conversationArchiveStorage.js';
import './FlowtaskProjectDetailPage.css';

const API_BASE = '/api';

function openConversationInNewTab(conversationId) {
  const id = encodeURIComponent(String(conversationId ?? '').trim());
  if (!id) return;
  window.open(`/c/${id}`, '_blank', 'noopener,noreferrer');
}

/**
 * FlowTask 项目详情主区：展示项目信息与本项目下的 Flops 对话入口。
 *
 * @param {{ projectId: string, getAuthHeaders: () => Record<string,string> }} props
 */
export default function FlowtaskProjectDetailPage({ projectId, getAuthHeaders }) {
  const navigate = useNavigate();
  const [project, setProject] = useState(null);
  const [conversations, setConversations] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const load = useCallback(async () => {
    const pid = String(projectId || '').trim();
    if (!pid) return;
    setLoading(true);
    setError(null);
    try {
      const headers = getAuthHeaders();
      const [pRes, cRes] = await Promise.all([
        fetch(`${API_BASE}/flowtask/projects/${encodeURIComponent(pid)}`, { headers }),
        fetch(`${API_BASE}/conversations?flowtask_project_id=${encodeURIComponent(pid)}`, { headers }),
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
      setProject(pJson.project || null);
      setConversations(Array.isArray(cJson) ? cJson : []);
    } catch (e) {
      setError(e?.message || String(e));
      setProject(null);
      setConversations([]);
    } finally {
      setLoading(false);
    }
  }, [projectId, getAuthHeaders]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    const onRefresh = () => void load();
    window.addEventListener('conversation-changed', onRefresh);
    window.addEventListener('conversation-updated', onRefresh);
    window.addEventListener('flowtask-projects-changed', onRefresh);
    return () => {
      window.removeEventListener('conversation-changed', onRefresh);
      window.removeEventListener('conversation-updated', onRefresh);
      window.removeEventListener('flowtask-projects-changed', onRefresh);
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

  const title = project?.name || '项目';
  const desc = typeof project?.description === 'string' ? project.description.trim() : '';
  const archivedProject = Boolean(project?.archived);
  const convCount = typeof project?.conversation_count === 'number' ? project.conversation_count : null;
  const lastEdit = project?.lastediteddatetime;

  return (
    <div className="flowtask-project-detail">
      <header className="flowtask-project-detail-header">
        <button
          type="button"
          className="flowtask-project-detail-back"
          onClick={() => navigate('/')}
          title="返回新对话"
        >
          <ArrowLeft size={18} strokeWidth={2} aria-hidden />
          <span>返回</span>
        </button>
        <div className="flowtask-project-detail-header-main">
          <Folder size={22} strokeWidth={2} aria-hidden className="flowtask-project-detail-title-icon" />
          <div className="flowtask-project-detail-title-block">
            <h1 className="flowtask-project-detail-title">{loading && !project ? '加载中…' : title}</h1>
            {archivedProject ? (
              <span className="flowtask-project-detail-badge flowtask-project-detail-badge--muted">FlowTask 已归档</span>
            ) : null}
          </div>
        </div>
      </header>

      <div className="flowtask-project-detail-body">
        {error ? (
          <div className="flowtask-project-detail-error" role="alert">
            {error}
          </div>
        ) : null}

        {!loading && !error && project ? (
          <>
            <section className="flowtask-project-detail-section" aria-labelledby="ft-proj-meta-heading">
              <h2 id="ft-proj-meta-heading" className="flowtask-project-detail-section-title">
                基本信息
              </h2>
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

            <section className="flowtask-project-detail-section" aria-labelledby="ft-proj-conv-heading">
              <h2 id="ft-proj-conv-heading" className="flowtask-project-detail-section-title">
                本项目中的对话
              </h2>
              {sortedConversations.length === 0 ? (
                <p className="flowtask-project-detail-empty">暂无归属本项目的对话。可在侧栏展开项目后拖动会话移入。</p>
              ) : (
                <ul className="flowtask-project-detail-conv-list">
                  {sortedConversations.map((c) => {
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
                          {arch ? (
                            <span className="flowtask-project-detail-conv-arch">已归档</span>
                          ) : null}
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
                  })}
                </ul>
              )}
            </section>
          </>
        ) : null}

        {loading ? (
          <p className="flowtask-project-detail-loading-hint" aria-live="polite">
            正在加载项目…
          </p>
        ) : null}
      </div>
    </div>
  );
}

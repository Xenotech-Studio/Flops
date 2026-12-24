import { useCallback, useEffect, useMemo, useState } from 'react';
import { sanitizeDraftConversationTitle } from './cowriterFlowDocTreeModel.js';
import './ConversationSubscriptions.css';

/**
 * 独立「草稿区可见授权」管理面板（与 ConversationSubscriptions 同构）。
 *
 * - 与对话内容可访问授权彼此独立：移除仅取消该对话草稿区在本对话侧栏与 Agent 目录树中的可见性，
 *   绝不撤销对话内容访问授权，也不影响按文档 ID 对 FlowDoc 文档的正常读写。
 * - 支持手动移除，也支持从本机已有对话列表中重新授予（幂等）。
 */
export default function ConversationDraftVisibility({
  conversationId,
  getAuthHeaders,
  conversationTitleById = null,
}) {
  const [grants, setGrants] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [busyId, setBusyId] = useState('');
  const [selectedAddId, setSelectedAddId] = useState('');
  const [adding, setAdding] = useState(false);

  const load = useCallback(async () => {
    const cid = String(conversationId || '').trim();
    if (!cid) return;
    setLoading(true);
    setError('');
    try {
      const res = await fetch(`/api/conversations/${encodeURIComponent(cid)}/draft-visibility`, {
        headers: { ...(getAuthHeaders?.() || {}) },
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      setGrants(Array.isArray(data?.grants) ? data.grants : []);
    } catch (e) {
      setError(e?.message || String(e));
      setGrants([]);
    } finally {
      setLoading(false);
    }
  }, [conversationId, getAuthHeaders]);

  useEffect(() => {
    void load();
  }, [load]);

  const notifyTreeChanged = () => {
    try {
      window.dispatchEvent(new CustomEvent('flowdocDocTreeChanged'));
    } catch { /* noop */ }
  };

  const revoke = useCallback(
    async (targetId) => {
      const cid = String(conversationId || '').trim();
      const tid = String(targetId || '').trim();
      if (!cid || !tid) return;
      setBusyId(tid);
      setError('');
      try {
        const res = await fetch(
          `/api/conversations/${encodeURIComponent(cid)}/draft-visibility/${encodeURIComponent(tid)}`,
          { method: 'DELETE', headers: { ...(getAuthHeaders?.() || {}) } },
        );
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        await load();
        notifyTreeChanged();
      } catch (e) {
        setError(e?.message || String(e));
      } finally {
        setBusyId('');
      }
    },
    [conversationId, getAuthHeaders, load],
  );

  const addGrant = useCallback(async () => {
    const cid = String(conversationId || '').trim();
    const tid = String(selectedAddId || '').trim();
    if (!cid || !tid) return;
    setAdding(true);
    setError('');
    try {
      const res = await fetch(`/api/conversations/${encodeURIComponent(cid)}/draft-visibility`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(getAuthHeaders?.() || {}),
        },
        body: JSON.stringify({ target_conversation_id: tid }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setSelectedAddId('');
      await load();
      notifyTreeChanged();
    } catch (e) {
      setError(e?.message || String(e));
    } finally {
      setAdding(false);
    }
  }, [conversationId, selectedAddId, getAuthHeaders, load]);

  const grantedIdSet = useMemo(
    () => new Set(grants.map((g) => String(g?.conversation_id || '').trim()).filter(Boolean)),
    [grants],
  );

  const addableOptions = useMemo(() => {
    const cid = String(conversationId || '').trim();
    const entries = [];
    if (conversationTitleById instanceof Map) {
      for (const [k, v] of conversationTitleById.entries()) {
        const id = String(k || '').trim();
        if (!id || id === cid || grantedIdSet.has(id)) continue;
        const label = sanitizeDraftConversationTitle(v, id) || '未命名对话';
        entries.push({ id, label });
      }
    } else if (conversationTitleById && typeof conversationTitleById === 'object') {
      for (const [k, v] of Object.entries(conversationTitleById)) {
        const id = String(k || '').trim();
        if (!id || id === cid || grantedIdSet.has(id)) continue;
        const label = sanitizeDraftConversationTitle(v, id) || '未命名对话';
        entries.push({ id, label });
      }
    }
    return entries;
  }, [conversationId, conversationTitleById, grantedIdSet]);

  const resolveLabel = (item) => {
    const id = String(item?.conversation_id || '').trim();
    const fromClient =
      conversationTitleById instanceof Map
        ? conversationTitleById.get(id)
        : conversationTitleById && typeof conversationTitleById === 'object'
          ? conversationTitleById[id]
          : '';
    const cleanClient = sanitizeDraftConversationTitle(fromClient, id);
    if (cleanClient) return cleanClient;
    const cleanServer = sanitizeDraftConversationTitle(item?.title, id);
    if (cleanServer) return cleanServer;
    return '未命名对话';
  };

  return (
    <section className="conv-subs" data-draft-visibility-panel="true">
      <h4 className="conv-subs-title">草稿区可见授权</h4>
      {loading ? <p className="conv-subs-empty">加载中…</p> : null}
      {error ? <p className="conv-subs-error">操作失败：{error}</p> : null}
      {!loading ? (
        <>
          <div className="conv-subs-block">
            <div className="conv-subs-label">本对话侧栏与目录树中可见的其他对话草稿区</div>
            {grants.length === 0 ? (
              <p className="conv-subs-empty">无（仅显示本对话自有草稿区）</p>
            ) : (
              <ul className="conv-subs-list">
                {grants.map((item) => {
                  const id = String(item?.conversation_id || '').trim();
                  return (
                    <li key={id} className="conv-subs-item" data-draft-vis-item={id}>
                      <span className="conv-subs-name">{resolveLabel(item)}</span>
                      {item?.encrypted ? <span className="conv-subs-badge">加密</span> : null}
                      <button
                        type="button"
                        className="conv-subs-unsub"
                        disabled={busyId === id}
                        onClick={() => revoke(id)}
                        title="仅移除该对话草稿区在本对话中的可见性，不撤销对话内容访问授权"
                      >
                        {busyId === id ? '处理中…' : '移除'}
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
          {addableOptions.length > 0 ? (
            <div className="conv-subs-block" style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
              <select
                aria-label="添加可见草稿区对话"
                value={selectedAddId}
                onChange={(e) => setSelectedAddId(e.target.value)}
                disabled={adding}
                style={{
                  flex: '1 1 auto',
                  minWidth: 0,
                  fontSize: 12,
                  padding: '3px 6px',
                  borderRadius: 6,
                  border: '1px solid var(--border-color, rgba(128, 128, 128, 0.35))',
                  background: 'transparent',
                  color: 'inherit',
                }}
              >
                <option value="">选择对话以添加草稿区可见…</option>
                {addableOptions.map((opt) => (
                  <option key={opt.id} value={opt.id}>
                    {opt.label}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="conv-subs-unsub"
                disabled={!selectedAddId || adding}
                onClick={addGrant}
              >
                {adding ? '添加中…' : '添加'}
              </button>
            </div>
          ) : null}
          <p className="conv-subs-hint">
            此授权仅控制本对话聊天侧栏与 Agent 目录树中的草稿区可见性；移除不会撤销对话内容访问授权，也不影响按文档 ID 正常读写 FlowDoc 文档。
          </p>
        </>
      ) : null}
    </section>
  );
}

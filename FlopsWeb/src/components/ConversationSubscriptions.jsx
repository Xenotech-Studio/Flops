import { useCallback, useEffect, useState } from 'react';
import './ConversationSubscriptions.css';

/**
 * 对话订阅关系面板（最小形态）。
 *
 * 展示三块：
 *  - 本对话订阅了谁（它们跑完会通知本对话）
 *  - 谁订阅了本对话（本对话跑完会通知它们）
 *  - 本对话 spawn 出、仍开着原生完成通知的子对话（与订阅表并存的老通道，一并展示免得用户困惑）
 *
 * 退订不需要任何密钥（纯关系删除），故直接走 DELETE 端点即可；**退订只是不再提醒，
 * 此前已获得的解密凭证一律保留**，这点在 UI 上明说，避免用户以为退订=断绝访问。
 * 订阅（尤其加密对话需授权）走 agent 的 conversation_subscription 工具，不在此处发起。
 *
 * @param {object} props
 * @param {string} props.conversationId
 * @param {() => Record<string,string>} props.getAuthHeaders
 */
export default function ConversationSubscriptions({ conversationId, getAuthHeaders }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [busyId, setBusyId] = useState('');

  const load = useCallback(async () => {
    const cid = String(conversationId || '').trim();
    if (!cid) return;
    setLoading(true);
    setError('');
    try {
      const res = await fetch(`/api/conversations/${encodeURIComponent(cid)}/subscriptions`, {
        headers: { ...(getAuthHeaders?.() || {}) },
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setData(await res.json());
    } catch (e) {
      setError(e?.message || String(e));
      setData(null);
    } finally {
      setLoading(false);
    }
  }, [conversationId, getAuthHeaders]);

  useEffect(() => { load(); }, [load]);

  const unsubscribe = useCallback(async (targetId) => {
    const cid = String(conversationId || '').trim();
    const tid = String(targetId || '').trim();
    if (!cid || !tid) return;
    setBusyId(tid);
    try {
      const res = await fetch(
        `/api/conversations/${encodeURIComponent(cid)}/subscriptions/${encodeURIComponent(tid)}`,
        { method: 'DELETE', headers: { ...(getAuthHeaders?.() || {}) } },
      );
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await load();
    } catch (e) {
      setError(e?.message || String(e));
    } finally {
      setBusyId('');
    }
  }, [conversationId, getAuthHeaders, load]);

  const renderLabel = (item) => {
    const id = String(item?.conversation_id || '');
    const title = String(item?.title || '').trim();
    if (title) return title;
    if (item?.encrypted) return `（加密对话 ${id.slice(0, 8)}）`;
    return id.slice(0, 8);
  };

  const rows = (list, opts = {}) => {
    const { unsub = false } = opts;
    if (!Array.isArray(list) || list.length === 0) {
      return <p className="conv-subs-empty">无</p>;
    }
    return (
      <ul className="conv-subs-list">
        {list.map((item) => {
          const id = String(item?.conversation_id || '');
          return (
            <li key={id} className="conv-subs-item">
              <span className="conv-subs-name" title={id}>{renderLabel(item)}</span>
              {item?.encrypted ? <span className="conv-subs-badge">加密</span> : null}
              {unsub ? (
                <button
                  type="button"
                  className="conv-subs-unsub"
                  disabled={busyId === id}
                  onClick={() => unsubscribe(id)}
                  title="不再接收它的完成通知（已有的访问权不受影响）"
                >
                  {busyId === id ? '处理中…' : '退订'}
                </button>
              ) : null}
            </li>
          );
        })}
      </ul>
    );
  };

  const nativeNotifying = Array.isArray(data?.native_children)
    ? data.native_children.filter((c) => c?.notifying)
    : [];

  return (
    <section className="conv-subs">
      <h4 className="conv-subs-title">订阅关系</h4>
      {loading ? <p className="conv-subs-empty">加载中…</p> : null}
      {error ? <p className="conv-subs-error">读取失败：{error}</p> : null}
      {data ? (
        <>
          <div className="conv-subs-block">
            <div className="conv-subs-label">本对话订阅了（它们跑完会通知本对话）</div>
            {rows(data.subscribed_to, { unsub: true })}
          </div>
          <div className="conv-subs-block">
            <div className="conv-subs-label">谁订阅了本对话（本对话跑完会通知它们）</div>
            {rows(data.subscribed_by)}
          </div>
          <div className="conv-subs-block">
            <div className="conv-subs-label">本对话派生、仍会回报完成的子对话</div>
            {rows(nativeNotifying, { unsub: true })}
          </div>
          <p className="conv-subs-hint">
            退订只是不再收到提醒，此前已获得的解密凭证仍然保留，之后照样能查看这些对话。
          </p>
        </>
      ) : null}
    </section>
  );
}

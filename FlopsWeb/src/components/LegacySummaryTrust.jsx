import { useEffect, useRef, useState } from 'react';
import { migrateLegacySummaries } from '../utils/legacySummaryTrust.js';

export default function LegacySummaryTrust({
  apiBase, userId, getAuthHeaders, getKUserBytes, buildConversationMetaUrl, getTransportPubkey,
}) {
  const [report, setReport] = useState({});
  const legacyTrustRunning = useRef(false);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  async function run(apply) {
    if (legacyTrustRunning.current) return;
    const ready = report.ready;
    if (apply && (!ready?.length || !window.confirm(
      `信任并迁移本人账号中已预检的 ${ready.length} 项旧摘要？摘要来源未经验证，内容可能已过时。`,
    ))) return;

    const authHeaders = new Headers(getAuthHeaders());
    authHeaders.delete('Content-Type');
    authHeaders.set('X-Flops-Expected-User-Id', encodeURIComponent(userId));
    const kUser = getKUserBytes();
    const stillCurrent = () => mounted.current;
    legacyTrustRunning.current = true;
    setReport({ running: true });
    try {
      const request = async (suffix, body) => {
        if (!stillCurrent()) throw new Error('legacy_summary_account_changed');
        const headers = new Headers(authHeaders);
        if (body) headers.set('Content-Type', 'application/json');
        const response = await fetch(`${apiBase}/legacy-summary-trust${suffix}`, {
          method: body ? 'POST' : 'GET',
          headers,
          body: body ? JSON.stringify(body) : undefined,
          cache: 'no-store',
        });
        if (!response.ok) throw new Error('legacy_summary_request_failed');
        return response.json();
      };
      let sessions = ready;
      const results = await migrateLegacySummaries({
        list: async () => {
          if (!apply) sessions = (await request('')).sessions;
          return sessions;
        },
        submit: (id, body) => request(`/${encodeURIComponent(id)}`, body),
        fetchConvMeta: async (id) => {
          if (!stillCurrent()) return null;
          const response = await fetch(buildConversationMetaUrl(id), { headers: authHeaders });
          return response.ok ? response.json() : null;
        },
        getKUserBytes: () => kUser,
        getTransportPubkey,
        apply,
        stillCurrent,
      });
      if (stillCurrent()) setReport({
        results: [...results],
        ready: apply ? [] : sessions.flatMap((session) => {
          const result = results.get(session.conversation_id);
          return result?.status === 'ready' ? [{ ...session, summary_id: result.summary_id }] : [];
        }),
      });
    } catch {
      if (stillCurrent()) setReport({ error: true });
    } finally {
      legacyTrustRunning.current = false;
    }
  }

  return (
    <details>
      <summary>恢复旧摘要</summary>
      <p>仅恢复本人账号的旧摘要，摘要来源未经验证。</p>
      <button type="button" disabled={report?.running} onClick={() => run(false)}>预检账号旧摘要</button>
      <button type="button" disabled={report?.running || !report?.ready?.length} onClick={() => run(true)}>信任并迁移账号旧摘要</button>
      {report?.running && <span role="status">正在检查账号会话…</span>}
      {report?.error && <span role="status">无法读取迁移状态</span>}
      {report?.results && (
        <details>
          <summary>结果（{report.results.length} 个会话）</summary>
          <ul>
            {report.results.map(([id, result]) => (
              <li key={id}>{id} {result.status} {result.budget_status} {result.source_verified === false && '来源未验证'}</li>
            ))}
          </ul>
        </details>
      )}
    </details>
  );
}

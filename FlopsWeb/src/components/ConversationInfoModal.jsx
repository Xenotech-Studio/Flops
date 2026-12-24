import { useEffect, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { SETTINGS_AGENT_MEMORY_HASH } from '../constants/settingsNavigation.js';
// 客户端消息加密原语全来自 chat-ui;本文件不再涉及 userSystem。
import {
  aesGcmDecrypt,
  base64ToBytes,
  deriveKAgentFromBlob,
  getCachedKAgent,
  setCachedKAgent,
} from '../flops-chat-ui';
import ConversationSubscriptions from './ConversationSubscriptions.jsx';
import ConversationDraftVisibility from './ConversationDraftVisibility.jsx';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import { formatUserDateTime } from '../utils/userTime.js';
import './ConversationInfoModal.css';

function formatAgentDisplayLabel(agentId) {
  const s = String(agentId || '').trim();
  if (!s || s === 'default') return 'FLOPS';
  return s;
}

function _resolveKAgentForAgent(agentId, agentProfile) {
  const aid = String(agentId || '').trim();
  if (!aid) return null;
  let kAgent = getCachedKAgent(aid);
  if (kAgent) return kAgent;
  const blob = String(agentProfile?.k_agent_blob || '').trim();
  if (!blob) return null;
  let kUserBytes = null;
  try {
    const kUserB64 = window.localStorage?.getItem('flops_kUser');
    if (kUserB64) kUserBytes = base64ToBytes(kUserB64);
  } catch { /* noop */ }
  if (!kUserBytes) return null;
  try {
    kAgent = deriveKAgentFromBlob(blob, kUserBytes);
    setCachedKAgent(aid, kAgent);
    return kAgent;
  } catch {
    return null;
  }
}

function _decryptImpressionSegments(segs, kAgent) {
  if (!Array.isArray(segs) || segs.length === 0) return [];
  return segs.map((seg) => {
    if (!seg || typeof seg !== 'object') return seg;
    if (typeof seg.summary === 'string') return seg;
    const ct = typeof seg.summary_ciphertext === 'string' ? seg.summary_ciphertext.trim() : '';
    if (!ct) return seg;
    if (!kAgent) {
      return { ...seg, summary: '[encrypted impression — K_agent unavailable]' };
    }
    try {
      const pt = aesGcmDecrypt(base64ToBytes(ct), kAgent);
      const val = JSON.parse(new TextDecoder().decode(pt));
      return { ...seg, summary: typeof val === 'string' ? val : '' };
    } catch (e) {
      return { ...seg, summary: `[encrypted impression — decrypt failed: ${e?.message || e}]` };
    }
  });
}

/**
 * @param {object} props
 * @param {boolean} props.open
 * @param {() => void} props.onClose
 * @param {object | null} props.summary — { id, title, updated_at, created_at?, message_count?, bound_agent_id?, agent_profile?, memory_impressions? }
 * @param {string[]} props.agentIds — 字母序 agent 列表，与后端缺省绑定一致
 */
export default function ConversationInfoModal({
  open,
  onClose,
  summary,
  agentIds,
  getAuthHeaders,
  conversationTitleById = null,
}) {
  const navigate = useNavigate();
  const { timeZone } = useDisplaySettings();

  const resolvedAgentId = useMemo(() => {
    const bound = String(summary?.bound_agent_id || '').trim();
    if (bound) return bound;
    const first = Array.isArray(agentIds) && agentIds.length > 0 ? String(agentIds[0]).trim() : '';
    return first || 'default';
  }, [summary?.bound_agent_id, agentIds]);

  useEffect(() => {
    if (!open) return undefined;
    function onKey(e) {
      if (e.key === 'Escape') onClose();
    }
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  const _kAgent = useMemo(
    () => _resolveKAgentForAgent(resolvedAgentId, summary?.agent_profile),
    [resolvedAgentId, summary?.agent_profile],
  );
  const impressions = useMemo(
    () => _decryptImpressionSegments(
      Array.isArray(summary?.memory_impressions) ? summary.memory_impressions : [],
      _kAgent,
    ),
    [summary?.memory_impressions, _kAgent],
  );

  if (!open || !summary) return null;

  const aid = resolvedAgentId;
  const agentDn = String(summary.agent_profile?.display_name || '').trim();
  const agentLine = agentDn ? `${agentDn}（${aid}）` : formatAgentDisplayLabel(aid);

  const goToAgentMemoryInSettings = () => {
    const q = aid ? `?agent=${encodeURIComponent(aid)}` : '';
    onClose();
    navigate(`/settings/agents${q}#${SETTINGS_AGENT_MEMORY_HASH}`);
  };

  return (
    <div
      className="conversation-info-modal-backdrop"
      role="presentation"
      onClick={onClose}
    >
      <div
        className="conversation-info-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="conversation-info-modal-title"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="conversation-info-modal-header">
          <h2 id="conversation-info-modal-title">对话信息</h2>
          <button type="button" className="conversation-info-modal-close" onClick={onClose} aria-label="关闭">
            ×
          </button>
        </div>

        <div className="conversation-info-modal-body">
          <dl className="conversation-info-dl">
            <dt>标题</dt>
            <dd>{summary.title || '新对话'}</dd>
            <dt>对话 ID</dt>
            <dd className="conversation-info-mono">{summary.id}</dd>
            {summary.created_at ? (
              <>
                <dt>创建时间</dt>
                <dd>{formatUserDateTime(summary.created_at, timeZone)}</dd>
              </>
            ) : null}
            <dt>更新时间</dt>
            <dd>{summary.updated_at ? formatUserDateTime(summary.updated_at, timeZone) : '—'}</dd>
            {typeof summary.message_count === 'number' ? (
              <>
                <dt>消息条数</dt>
                <dd>{summary.message_count}</dd>
              </>
            ) : null}
            <dt>逻辑 agent</dt>
            <dd>{agentLine}</dd>
            <dt>本对话的对话印象</dt>
            <dd className="conversation-info-conv-impression">
              {impressions.length > 0 ? (
                <ul className="conversation-info-impression-list">
                  {impressions.map((seg, idx) => (
                    <li key={seg.segment_id || `imp-${idx}`} className="conversation-info-impression-item">
                      <div className="conversation-info-impression-meta">
                        {seg.calendar_day ? <span>{seg.calendar_day}</span> : null}
                        {seg.started_at ? (
                          <span className="conversation-info-impression-time">{formatUserDateTime(seg.started_at, timeZone) || seg.started_at}</span>
                        ) : null}
                      </div>
                      <pre className="conversation-info-impression-pre">
                        {typeof seg.summary === 'string' ? seg.summary : ''}
                      </pre>
                    </li>
                  ))}
                </ul>
              ) : (
                <span className="conversation-info-impression-empty">
                  暂无。记忆管理员在轮次结束后可能写入；长时间无对话后再继续会新开一段印象。
                </span>
              )}
            </dd>
          </dl>

          <ConversationSubscriptions
            conversationId={summary.id}
            getAuthHeaders={getAuthHeaders}
          />

          <ConversationDraftVisibility
            conversationId={summary.id}
            getAuthHeaders={getAuthHeaders}
            conversationTitleById={conversationTitleById}
          />

          <p className="conversation-info-memory-hint">
            长期 / 近期 / 按日记忆在设置里编辑，并与当前逻辑 agent 下所有会话共享。
          </p>
          <button
            type="button"
            className="conversation-info-open-settings-memory"
            onClick={goToAgentMemoryInSettings}
          >
            查看中长期记忆 &gt;&gt;
          </button>
        </div>
      </div>
    </div>
  );
}

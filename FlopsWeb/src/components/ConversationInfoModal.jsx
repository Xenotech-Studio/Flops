import { useEffect, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { SETTINGS_AGENT_MEMORY_HASH } from '../constants/settingsNavigation.js';
import { AttachmentIcon } from '../flops-chat-ui/attachmentIcon.jsx';
import './ConversationInfoModal.css';

function formatAgentDisplayLabel(agentId) {
  const s = String(agentId || '').trim();
  if (!s || s === 'default') return 'FLOPS';
  return s;
}

function formatAttachmentSize(bytes) {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`;
}

function classifyAttachment(att) {
  const mt = String(att?.mime_type || '').toLowerCase();
  if (mt.startsWith('image/')) return 'image';
  if (mt.startsWith('video/')) return 'video';
  if (mt.startsWith('audio/')) return 'audio';
  const fn = String(att?.filename || att?.url || '').toLowerCase();
  if (/\.(png|jpe?g|gif|webp|bmp|svg|heic|avif)$/.test(fn)) return 'image';
  if (/\.(mp4|mov|webm|mkv|avi|m4v)$/.test(fn)) return 'video';
  if (/\.(mp3|wav|flac|ogg|m4a|aac)$/.test(fn)) return 'audio';
  return 'other';
}

const ATTACHMENT_GROUP_ORDER = [
  ['image', '图片'],
  ['video', '视频'],
  ['audio', '音频'],
  ['other', '文件'],
];

function formatAttachmentTime(iso) {
  if (!iso) return '';
  try {
    return new Date(iso).toLocaleString('zh-CN');
  } catch {
    return '';
  }
}

/**
 * @param {object} props
 * @param {boolean} props.open
 * @param {() => void} props.onClose
 * @param {object | null} props.summary — { id, title, updated_at, created_at?, message_count?, bound_agent_id?, agent_profile?, memory_impressions? }
 * @param {string[]} props.agentIds — 字母序 agent 列表，与后端缺省绑定一致
 */
export default function ConversationInfoModal({ open, onClose, summary, agentIds }) {
  const navigate = useNavigate();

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

  const attachmentGroups = useMemo(() => {
    const list = Array.isArray(summary?.attachments) ? summary.attachments : [];
    const buckets = new Map();
    for (const att of list) {
      if (!att || typeof att !== 'object') continue;
      const url = String(att.url || '').trim();
      if (!url) continue;
      const kind = classifyAttachment(att);
      if (!buckets.has(kind)) buckets.set(kind, []);
      buckets.get(kind).push(att);
    }
    const ordered = [];
    for (const [kind, label] of ATTACHMENT_GROUP_ORDER) {
      const items = buckets.get(kind);
      if (items && items.length > 0) ordered.push({ kind, label, items });
    }
    return ordered;
  }, [summary?.attachments]);
  const attachmentTotal = attachmentGroups.reduce((acc, g) => acc + g.items.length, 0);

  if (!open || !summary) return null;

  const impressions = Array.isArray(summary.memory_impressions) ? summary.memory_impressions : [];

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
                <dd>{new Date(summary.created_at).toLocaleString('zh-CN')}</dd>
              </>
            ) : null}
            <dt>更新时间</dt>
            <dd>{summary.updated_at ? new Date(summary.updated_at).toLocaleString('zh-CN') : '—'}</dd>
            {typeof summary.message_count === 'number' ? (
              <>
                <dt>消息条数</dt>
                <dd>{summary.message_count}</dd>
              </>
            ) : null}
            <dt>逻辑 agent</dt>
            <dd>{agentLine}</dd>
            <dt>本对话的文件</dt>
            <dd>
              {attachmentTotal > 0 ? (
                <div className="conversation-info-attachments">
                  {attachmentGroups.map((g) => (
                    <div key={g.kind} className="conversation-info-attachment-group">
                      <div className="conversation-info-attachment-group-title">
                        {g.label}（{g.items.length}）
                      </div>
                      <ul className="conversation-info-attachment-list">
                        {g.items.map((att) => {
                          const size = formatAttachmentSize(att.size_bytes);
                          const ts = formatAttachmentTime(att.created_at);
                          const sourceLabel = att.source === 'agent'
                            ? `由${agentDn || formatAgentDisplayLabel(aid)}上传`
                            : '用户上传';
                          return (
                            <li key={att.url} className="conversation-info-attachment-item">
                              <div className="conversation-info-attachment-row">
                                <span className="conversation-info-attachment-icon" aria-hidden="true">
                                  <AttachmentIcon
                                    filename={att.filename}
                                    mimeType={att.mime_type}
                                    size={18}
                                  />
                                </span>
                                <div className="conversation-info-attachment-text">
                                  <a
                                    href={att.url}
                                    target="_blank"
                                    rel="noopener noreferrer"
                                    className="conversation-info-attachment-link"
                                    title={att.url}
                                  >
                                    {att.filename || 'attachment'}
                                  </a>
                                  <div className="conversation-info-attachment-meta">
                                    <span className="conversation-info-attachment-source">{sourceLabel}</span>
                                    {size ? <span>{size}</span> : null}
                                    {ts ? <span>{ts}</span> : null}
                                  </div>
                                </div>
                              </div>
                            </li>
                          );
                        })}
                      </ul>
                    </div>
                  ))}
                </div>
              ) : (
                <span className="conversation-info-attachment-empty">暂无</span>
              )}
            </dd>
            <dt>本对话的对话印象</dt>
            <dd className="conversation-info-conv-impression">
              {impressions.length > 0 ? (
                <ul className="conversation-info-impression-list">
                  {impressions.map((seg, idx) => (
                    <li key={seg.segment_id || `imp-${idx}`} className="conversation-info-impression-item">
                      <div className="conversation-info-impression-meta">
                        {seg.calendar_day ? <span>{seg.calendar_day}</span> : null}
                        {seg.started_at ? (
                          <span className="conversation-info-impression-time">{seg.started_at}</span>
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

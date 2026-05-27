import { useCallback, useEffect, useMemo, useState } from 'react';
import { authStorage } from '../userSystem/index.js';
// 客户端消息加密原语 → chat-ui(K_conv/K_agent cache、AES primitive、derive helpers)。
import {
  base64ToBytes,
  bytesToBase64,
  deriveKAgentFromBlob,
  getCachedKAgent,
  getCachedKConv,
  setCachedKAgent,
} from '../flops-chat-ui';
import './ConversationDiagModal.css';

const DIAG_BLOB_PREFIX = 'flops-diag:v1:';

function _buildDiagBlob({ convId, userId, boundAgentId, kConvBytes, kAgentBytes }) {
  const payload = {
    schema_version: 1,
    conv_id: convId,
    user_id: userId || null,
    bound_agent_id: boundAgentId || null,
    exported_at: new Date().toISOString(),
  };
  if (kConvBytes) payload.k_conv_b64 = bytesToBase64(kConvBytes);
  if (kAgentBytes) payload.k_agent_b64 = bytesToBase64(kAgentBytes);
  const jsonBytes = new TextEncoder().encode(JSON.stringify(payload));
  return DIAG_BLOB_PREFIX + bytesToBase64(jsonBytes);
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

/**
 * 给加密对话用的「复制诊断资料」弹框。从 conversation 拿 id / bound_agent_id /
 * agent_profile；K_conv 从 cache 取；K_agent 可勾选包含。
 *
 * @param {object} props
 * @param {boolean} props.open
 * @param {() => void} props.onClose
 * @param {object} props.conversation — 当前对话对象（要含 id / bound_agent_id / agent_profile）
 */
export default function ConversationDiagModal({ open, onClose, conversation }) {
  const [includeAgent, setIncludeAgent] = useState(false);
  const [flash, setFlash] = useState('');

  useEffect(() => {
    if (!open) return undefined;
    function onKey(e) {
      if (e.key === 'Escape') onClose();
    }
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  useEffect(() => {
    if (!open) {
      setIncludeAgent(false);
      setFlash('');
    }
  }, [open]);

  const isEncrypted = Boolean(conversation?.encrypted);
  const boundAgentId = String(conversation?.bound_agent_id || '').trim();
  const isAgentEncrypted = Boolean(conversation?.agent_profile?.encrypted);
  const kAgent = useMemo(
    () => (isAgentEncrypted
      ? _resolveKAgentForAgent(boundAgentId, conversation?.agent_profile)
      : null),
    [isAgentEncrypted, boundAgentId, conversation?.agent_profile],
  );
  const canIncludeAgent = Boolean(kAgent);

  const handleCopy = useCallback(async () => {
    try {
      const convId = String(conversation?.id || '').trim();
      if (!convId) throw new Error('对话 ID 未就绪');
      let kConv = null;
      if (isEncrypted) {
        kConv = getCachedKConv(convId);
        if (!kConv) throw new Error('K_conv 未缓存，请先在本对话里发送或拉一次消息');
      }
      const { userId } = authStorage.get() || {};
      const blob = _buildDiagBlob({
        convId,
        userId,
        boundAgentId,
        kConvBytes: kConv || undefined,
        kAgentBytes: includeAgent && kAgent ? kAgent : undefined,
      });
      await navigator.clipboard.writeText(blob);
      setFlash('已复制到剪贴板');
      setTimeout(() => setFlash(''), 2200);
    } catch (e) {
      console.error('[diag] copy failed:', e);
      setFlash(`复制失败：${e?.message || e}`);
      setTimeout(() => setFlash(''), 3500);
    }
  }, [conversation?.id, isEncrypted, boundAgentId, includeAgent, kAgent]);

  if (!open) return null;

  return (
    <div className="conv-diag-modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="conv-diag-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="conv-diag-modal-title"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="conv-diag-modal-header">
          <h2 id="conv-diag-modal-title">复制诊断资料发给开发者</h2>
          <button type="button" className="conv-diag-modal-close" onClick={onClose} aria-label="关闭">
            ×
          </button>
        </div>

        <div className="conv-diag-modal-body">
          {isEncrypted ? (
            <>
              <p className="conv-diag-modal-hint">
                本对话端到端加密，开发者默认看不到任何原文。下方按钮会把本对话的解密钥匙
                （K_conv）复制到剪贴板，发给可信开发者后他们才能解开本对话内容用于排查问题。
              </p>
              <p className="conv-diag-modal-warn">
                <strong>导出后不可撤回，请只发给你信任的开发者。</strong>
              </p>
            </>
          ) : (
            <p className="conv-diag-modal-hint">
              本对话未端到端加密，开发者本来就可以在后台读到内容。下方按钮复制的是对话定位信息
              （对话 ID + 你的 user_id），方便开发者直接打开本对话排查问题，不包含任何钥匙。
            </p>
          )}

          {isAgentEncrypted ? (
            <label className={`conv-diag-modal-checkbox${canIncludeAgent ? '' : ' is-disabled'}`}>
              <input
                type="checkbox"
                checked={includeAgent && canIncludeAgent}
                onChange={(e) => setIncludeAgent(e.target.checked)}
                disabled={!canIncludeAgent}
              />
              <span>
                也包含 agent 记忆钥匙（K_agent）
                <small>
                  {canIncludeAgent
                    ? '——开发者可解开此 agent 在所有对话里的记忆，授权范围更大'
                    : '——本机暂无 K_agent（请先在设置里打开此 agent 一次），暂不可勾选'}
                </small>
              </span>
            </label>
          ) : null}

          <div className="conv-diag-modal-actions">
            <button type="button" className="conv-diag-modal-copy-btn" onClick={handleCopy}>
              复制诊断资料
            </button>
            {flash ? <span className="conv-diag-modal-flash">{flash}</span> : null}
          </div>
        </div>
      </div>
    </div>
  );
}

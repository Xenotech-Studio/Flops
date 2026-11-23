import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ChevronRight, X } from 'lucide-react';
import { useAuthContext } from '../userSystem/app/index.js';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import { formatUserDateTime } from '../utils/userTime.js';
import './Devices.css';

const API_BASE = '/api';
const REFRESH_INTERVAL_MS = 3000;

/** 执行端 capability 与友好名称 */
const CAPABILITY_LABELS = {
  'executor.command.exec': { label: '执行命令' },
  'executor.files.list': { label: '列出文件' },
  'executor.files.read': { label: '读取文件' },
  'executor.project.run_summary': { label: '项目运行摘要' },
  'executor.task.list': { label: '后台任务列表' },
  'executor.task.stop': { label: '停止后台任务' },
  'executor.task.wait': { label: '等待后台任务' },
  'executor.task.detail': { label: '后台任务详情' },
  'executor.skills.install': { label: '安装 Skill' },
  'executor.skills.invoke': { label: '激活 Skill' },
  'executor.cursor.agent': { label: 'Cursor Agent' },
};

function getCapabilityLabel(cap) {
  return CAPABILITY_LABELS[cap]?.label ?? cap;
}

/** Redis 中 core_version 可能为字符串或兼容结构 */
function formatCoreVersion(raw) {
  if (raw == null || raw === '') return null;
  if (typeof raw === 'string' || typeof raw === 'number') {
    const s = String(raw).trim();
    return s || null;
  }
  if (typeof raw === 'object' && raw !== null) {
    const v = raw.version ?? raw.semver ?? raw.text;
    if (v != null && String(v).trim()) return String(v).trim();
  }
  return null;
}

function formatTime(raw, timeZone) {
  return formatUserDateTime(raw, timeZone, {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  }) || (raw ? String(raw) : '—');
}

/** @param {unknown} raw */
function normalizeWorkspaceSkills(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const slug = String(item.skill_slug ?? '').trim();
    if (!slug) continue;
    out.push({
      skill_slug: slug,
      skill_md_relative: String(item.skill_md_relative ?? '').trim(),
      description: String(item.description ?? '').trim(),
    });
  }
  out.sort((a, b) => a.skill_slug.localeCompare(b.skill_slug, 'en'));
  return out;
}

/** 共享设备上的密钥托管与可见性提示（服务端也随 API 返回同一段文字）。 */
const SHARE_NOTICE_FALLBACK =
  '共享执行端上运行的命令、文件和输出对机器主人可见；加密对话在这台机器上跑后台任务时，该对话的解密密钥会临时保存在这台机器上（仅该对话，不含账号主密钥），机器主人有能力获取它，也能修改自己设备上已派发任务的输出和完成状态。';

function formatShareError(err) {
  const msg = String(err?.message || err || '');
  if (/user not found/i.test(msg)) return '找不到该账号';
  if (/cannot share a device with yourself/i.test(msg)) return '不能把设备共享给自己';
  if (/shared devices cannot be re-shared/i.test(msg)) return '共享设备不可再转授';
  if (/too many/i.test(msg)) return '操作过于频繁，请稍后再试';
  return msg || '操作失败';
}

const FOCUSABLE_SELECTOR =
  'button:not(:disabled), input:not(:disabled), textarea:not(:disabled), select:not(:disabled), a[href], [tabindex]:not([tabindex="-1"])';

/**
 * 弹窗内的共享管理：列出已授权账号、按账号 ID 授权、逐个撤回。
 * 共享来的设备不渲染本组件（服务端也会拒绝转授）。
 */
function DeviceShareManager({ device, getAuthHeaders, onSharesUpdated, onRefresh }) {
  const grantees = useMemo(
    () => (Array.isArray(device?.shared_with) ? device.shared_with : []),
    [device?.shared_with],
  );
  const [target, setTarget] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [messageTone, setMessageTone] = useState('status');
  const deviceId = String(device?.device_id || '');

  useEffect(() => {
    setTarget('');
    setMessage('');
    setMessageTone('status');
  }, [deviceId]);

  const call = useCallback(async (method, path, body) => {
    const response = await fetch(`${API_BASE}/local_executor/devices/${encodeURIComponent(deviceId)}/shares${path}`, {
      method,
      headers: { ...getAuthHeaders(), ...(body ? { 'Content-Type': 'application/json' } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    if (!response.ok) {
      const detail = payload && typeof payload.detail === 'string' ? payload.detail : `HTTP ${response.status}`;
      throw new Error(detail);
    }
    return payload;
  }, [deviceId, getAuthHeaders]);

  const grant = useCallback(async () => {
    const uid = target.trim();
    if (!uid || busy) return;
    setBusy(true);
    setMessage('');
    setMessageTone('status');
    try {
      const payload = await call('POST', '', { user_id: uid });
      const granted = payload?.grantee && typeof payload.grantee === 'object'
        ? payload.grantee
        : { user_id: uid, granted_at: new Date().toISOString() };
      const next = grantees.some((g) => g?.user_id === granted.user_id)
        ? grantees
        : [...grantees, granted];
      onSharesUpdated?.(deviceId, next);
      setTarget('');
      setMessage(`已授权给 ${uid}`);
      setMessageTone('status');
      onRefresh?.();
    } catch (e) {
      setMessage(`授权失败：${formatShareError(e)}`);
      setMessageTone('error');
    } finally {
      setBusy(false);
    }
  }, [target, busy, call, grantees, onSharesUpdated, deviceId, onRefresh]);

  const revoke = useCallback(async (uid) => {
    if (busy) return;
    setBusy(true);
    setMessage('');
    setMessageTone('status');
    try {
      await call('DELETE', `/${encodeURIComponent(uid)}`);
      const next = grantees.filter((g) => g?.user_id !== uid);
      onSharesUpdated?.(deviceId, next);
      setMessage(`已撤回 ${uid} 的授权（对方已启动的后台任务不会被强停）`);
      setMessageTone('status');
      onRefresh?.();
    } catch (e) {
      setMessage(`撤回失败：${formatShareError(e)}`);
      setMessageTone('error');
    } finally {
      setBusy(false);
    }
  }, [busy, call, grantees, onSharesUpdated, deviceId, onRefresh]);

  return (
    <div className="device-share-body">
      <p className="device-share-notice">
        被授权的账号可以像操作自己的设备一样操作这台机器（浏览器能力暂不共享），不能再转授；你可以随时撤回。
        {' '}{SHARE_NOTICE_FALLBACK}
      </p>
      {grantees.length > 0 ? (
        <ul className="device-share-list">
          {grantees.map((g) => (
            <li key={g.user_id} className="device-share-row">
              <code>{g.user_id}</code>
              <button type="button" className="devices-btn" disabled={busy} onClick={() => revoke(g.user_id)}>
                撤回
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <span className="device-card-empty-hint">尚未共享给任何账号</span>
      )}
      <div className="device-share-form">
        <input
          type="text"
          className="device-share-input"
          placeholder="对方账号 ID"
          value={target}
          disabled={busy}
          onChange={(e) => setTarget(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault();
              grant();
            }
          }}
          aria-label="被授权账号 ID"
        />
        <button type="button" className="devices-btn" disabled={busy || !target.trim()} onClick={grant}>
          授权
        </button>
      </div>
      {message ? (
        <div
          className={`device-share-message${messageTone === 'error' ? ' is-error' : ''}`}
          role={messageTone === 'error' ? 'alert' : 'status'}
        >
          {message}
        </div>
      ) : null}
    </div>
  );
}

/**
 * 点击设备卡片后打开的配置弹窗：改名、设备信息、共享授权/撤回、能力与工作区技能。
 */
export function DeviceConfigModal({
  device,
  timeZone,
  getAuthHeaders,
  onClose,
  onRenamed,
  onSharesUpdated,
  onRefresh,
}) {
  const titleId = useId();
  const dialogRef = useRef(null);
  const backdropArmedRef = useRef(false);
  const deviceId = String(device?.device_id || '');
  const currentName = String(device?.device_name || '');
  const isShared = device?.shared === true;
  const isOnline = device?.online === true;
  const canEditName = isOnline && !isShared;

  const [draftName, setDraftName] = useState(currentName);
  const [submitting, setSubmitting] = useState(false);
  const [renameError, setRenameError] = useState('');
  const [renameStatus, setRenameStatus] = useState('');

  // 切换设备时重置改名表单与提示；同设备名称变更时仅同步草稿，保留刚刚保存成功的提示
  useEffect(() => {
    setDraftName(currentName);
    setRenameError('');
    setRenameStatus('');
  }, [deviceId]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    setDraftName(currentName);
  }, [currentName]);

  // 在线变为离线时清理未提交的改名错误，避免误触 409
  useEffect(() => {
    if (!isOnline) {
      setDraftName(currentName);
      setRenameError('');
    }
  }, [isOnline, currentName]);

  useEffect(() => {
    dialogRef.current?.focus();
  }, [deviceId]);

  useEffect(() => {
    const onKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        e.stopImmediatePropagation?.();
        onClose();
        return;
      }
      if (e.key === 'Tab' && dialogRef.current) {
        const items = [...dialogRef.current.querySelectorAll(FOCUSABLE_SELECTOR)];
        if (items.length === 0) return;
        const first = items[0];
        const last = items[items.length - 1];
        if (e.shiftKey) {
          if (document.activeElement === first || document.activeElement === dialogRef.current) {
            e.preventDefault();
            last.focus();
          }
        } else if (document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    };
    // capture 阶段先于外层 SettingsModalOverlay 的 document keydown 监听器处理 Escape，
    // 保证按 Esc 只关本配置弹窗，不把整个设置弹窗一起关掉。
    document.addEventListener('keydown', onKeyDown, true);
    return () => document.removeEventListener('keydown', onKeyDown, true);
  }, [onClose]);

  const handleRenameSubmit = useCallback(async (e) => {
    e?.preventDefault?.();
    if (!canEditName || submitting) return;
    const trimmed = draftName.trim();
    if (!trimmed) {
      setRenameError('设备名不能为空');
      setRenameStatus('');
      return;
    }
    if (trimmed.length > 128) {
      setRenameError('设备名过长（≤128 字符）');
      setRenameStatus('');
      return;
    }
    if (trimmed === currentName) {
      setRenameError('');
      return;
    }
    setSubmitting(true);
    setRenameError('');
    setRenameStatus('');
    try {
      const response = await fetch(`${API_BASE}/local_executor/devices/${encodeURIComponent(deviceId)}`, {
        method: 'PATCH',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ device_name: trimmed }),
      });
      if (!response.ok) {
        let detail = `HTTP ${response.status}`;
        try {
          const errPayload = await response.json();
          if (errPayload && typeof errPayload.detail === 'string') detail = errPayload.detail;
        } catch {
          /* ignore */
        }
        setRenameError(detail);
        return;
      }
      const payload = await response.json();
      const savedName = String(payload?.device_name || trimmed);
      onRenamed?.(deviceId, savedName);
      setDraftName(savedName);
      setRenameStatus('设备名已更新');
    } catch (err) {
      setRenameError(err?.message || String(err));
    } finally {
      setSubmitting(false);
    }
  }, [canEditName, submitting, draftName, currentName, deviceId, getAuthHeaders, onRenamed]);

  const workspaceSkills = useMemo(() => normalizeWorkspaceSkills(device?.workspace_skills), [device?.workspace_skills]);
  const caps = useMemo(() => (Array.isArray(device?.capabilities) ? device.capabilities : []), [device?.capabilities]);
  const coreVer = formatCoreVersion(device?.core_version);
  const displayTitle = currentName || deviceId || 'Unknown Device';
  const granteesCount = Array.isArray(device?.shared_with) ? device.shared_with.length : 0;

  if (!device || typeof document === 'undefined') return null;

  return createPortal(
    <div
      className="device-config-modal-backdrop"
      role="presentation"
      onMouseDownCapture={(e) => {
        backdropArmedRef.current = e.target === e.currentTarget;
      }}
      onClick={(e) => {
        const hit = backdropArmedRef.current && e.target === e.currentTarget;
        backdropArmedRef.current = false;
        if (hit) onClose();
      }}
    >
      <section
        ref={dialogRef}
        className="device-config-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
      >
        <header className="device-config-modal-header">
          <div className="device-config-modal-title-wrap">
            <div className="device-config-modal-title-row">
              <span
                className={`device-status-dot ${isOnline ? 'is-online' : 'is-offline'}`}
                aria-hidden
              />
              <h3 id={titleId} className="device-config-modal-title" title={displayTitle}>
                {displayTitle}
              </h3>
              {isShared ? (
                <span
                  className="device-shared-badge"
                  title={`由 ${device.owner_user_id || '其他账号'} 共享给你`}
                >
                  shared
                </span>
              ) : null}
              <span className={`device-status-text ${isOnline ? 'is-online' : 'is-offline'}`}>
                {isOnline ? 'online' : 'offline'}
              </span>
            </div>
            {coreVer ? (
              <div className="device-config-modal-subtitle">
                <span className="device-core-pill" title="设备上报的 Flops Core 版本">
                  Core {coreVer}
                </span>
              </div>
            ) : null}
          </div>
          <button
            type="button"
            className="device-config-modal-close"
            onClick={onClose}
            aria-label="关闭弹窗"
          >
            <X size={18} aria-hidden="true" />
          </button>
        </header>

        <div className="device-config-modal-body">
          <section className="device-config-section">
            <h4 className="device-config-section-title">设备名称</h4>
            {canEditName ? (
              <form className="device-config-rename-form" onSubmit={handleRenameSubmit}>
                <input
                  type="text"
                  className="device-config-input"
                  value={draftName}
                  maxLength={128}
                  disabled={submitting}
                  onChange={(e) => {
                    setDraftName(e.target.value);
                    if (renameError) setRenameError('');
                    if (renameStatus) setRenameStatus('');
                  }}
                  aria-label="设备名"
                />
                <button
                  type="submit"
                  className="devices-btn devices-btn--primary"
                  disabled={submitting || draftName.trim() === currentName}
                >
                  {submitting ? '保存中…' : '保存'}
                </button>
              </form>
            ) : (
              <p className="device-config-readonly-hint">
                {isShared
                  ? `由 ${device.owner_user_id || '其他账号'} 共享给你，仅设备主人可修改名称。`
                  : '设备当前离线，暂不支持改名；重新上线后可修改。'}
              </p>
            )}
            {renameError ? (
              <div className="device-card-name-edit-error" role="alert">
                {renameError}
              </div>
            ) : null}
            {renameStatus ? (
              <div className="device-share-message" role="status">
                {renameStatus}
              </div>
            ) : null}
          </section>

          <section className="device-config-section">
            <h4 className="device-config-section-title">设备信息</h4>
            <dl className="device-card-meta-grid device-config-meta-grid">
              {isShared ? (
                <div className="device-card-meta-row">
                  <dt>owner</dt>
                  <dd title={device.owner_user_id || ''}>
                    <code>{device.owner_user_id || '—'}</code>
                  </dd>
                </div>
              ) : null}
              <div className="device-card-meta-row">
                <dt>device_id</dt>
                <dd title={deviceId}>
                  <code>{deviceId || '—'}</code>
                </dd>
              </div>
              <div className="device-card-meta-row">
                <dt>heartbeat</dt>
                <dd>{formatTime(device.last_heartbeat_at, timeZone)}</dd>
              </div>
              <div className="device-card-meta-row device-card-meta-row--stretch">
                <dt>workspace</dt>
                <dd title={device.workspace_root || ''}>
                  <code>{device.workspace_root || '—'}</code>
                </dd>
              </div>
            </dl>
            {isShared ? (
              <div className="device-shared-notice" role="note">
                {device.key_custody_notice || SHARE_NOTICE_FALLBACK}
              </div>
            ) : null}
          </section>

          <section className="device-config-section">
            <div className="device-config-section-head">
              <h4 className="device-config-section-title">共享给其他账号</h4>
              {!isShared ? (
                <span className="device-config-section-count">{granteesCount}</span>
              ) : null}
            </div>
            {!isShared ? (
              <DeviceShareManager
                device={device}
                getAuthHeaders={getAuthHeaders}
                onSharesUpdated={onSharesUpdated}
                onRefresh={onRefresh}
              />
            ) : (
              <p className="device-config-readonly-hint">
                此设备由 {device.owner_user_id || '其他账号'} 共享给你，不可再转授给其他账号。
              </p>
            )}
          </section>

          <section className="device-config-section">
            <div className="device-config-section-head">
              <h4 className="device-config-section-title">能力</h4>
              <span className="device-config-section-count">{caps.length}</span>
            </div>
            {caps.length > 0 ? (
              <div className="device-capabilities-compact">
                {caps.map((cap) => (
                  <span key={cap} className="device-capability-chip" title={cap}>
                    {getCapabilityLabel(cap)}
                  </span>
                ))}
              </div>
            ) : (
              <span className="device-card-empty-hint">无上报能力</span>
            )}
          </section>

          <section className="device-config-section">
            <div className="device-config-section-head">
              <h4 className="device-config-section-title">工作区技能</h4>
              <span className="device-config-section-count">{workspaceSkills.length}</span>
            </div>
            {workspaceSkills.length > 0 ? (
              <ul className="device-skills-compact-list">
                {workspaceSkills.map((sk) => (
                  <li key={sk.skill_slug} className="device-skill-row">
                    <span className="device-skill-compact-slug">{sk.skill_slug}</span>
                    {sk.description ? (
                      <span className="device-skill-compact-desc" title={sk.description}>
                        {sk.description}
                      </span>
                    ) : null}
                    {sk.skill_md_relative ? (
                      <span className="device-skill-compact-path" title={sk.skill_md_relative}>
                        <code>{sk.skill_md_relative}</code>
                      </span>
                    ) : null}
                  </li>
                ))}
              </ul>
            ) : (
              <span className="device-card-empty-hint">无工作区技能</span>
            )}
          </section>
        </div>

        <footer className="device-config-modal-footer">
          <button type="button" className="devices-btn" onClick={onClose}>
            关闭
          </button>
        </footer>
      </section>
    </div>,
    document.body,
  );
}

/**
 * 设置弹窗 ·「设备管理」分区：点击任意设备卡片打开配置弹窗。
 */
export function DevicesSettingsPanel({ pollIntervalMs = REFRESH_INTERVAL_MS } = {}) {
  const { getAuthHeaders } = useAuthContext();
  const { timeZone } = useDisplaySettings();
  const [devices, setDevices] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [lastUpdatedAt, setLastUpdatedAt] = useState('');
  const [selectedDeviceId, setSelectedDeviceId] = useState('');
  const lastTriggerRef = useRef(null);

  const loadDevices = useCallback(async ({ silent = false } = {}) => {
    if (!silent) {
      setLoading(true);
    }
    setError('');
    try {
      const response = await fetch(`${API_BASE}/local_executor/devices`, {
        headers: getAuthHeaders(),
      });
      if (!response.ok) {
        const text = await response.text();
        throw new Error(text || `HTTP ${response.status}`);
      }
      const payload = await response.json();
      const list = Array.isArray(payload?.devices) ? payload.devices : [];
      setDevices(list);
      setLastUpdatedAt(new Date().toISOString());
    } catch (e) {
      setError(e.message || String(e));
    } finally {
      if (!silent) {
        setLoading(false);
      }
    }
  }, [getAuthHeaders]);

  useEffect(() => {
    loadDevices();
  }, [loadDevices]);

  useEffect(() => {
    if (!pollIntervalMs || pollIntervalMs <= 0) return undefined;
    const timer = setInterval(() => {
      loadDevices({ silent: true });
    }, pollIntervalMs);
    return () => clearInterval(timer);
  }, [loadDevices, pollIntervalMs]);

  const closeModal = useCallback(() => {
    setSelectedDeviceId('');
    const trigger = lastTriggerRef.current;
    lastTriggerRef.current = null;
    if (trigger?.isConnected) {
      trigger.focus?.();
    }
  }, []);

  const openModal = useCallback((deviceId, triggerEl) => {
    lastTriggerRef.current = triggerEl || null;
    setSelectedDeviceId(String(deviceId || ''));
  }, []);

  const selectedDevice = useMemo(
    () => (selectedDeviceId ? devices.find((d) => d?.device_id === selectedDeviceId) || null : null),
    [devices, selectedDeviceId],
  );

  // 若打开中的设备从列表消失（如共享被主人撤回），自动关闭弹窗并恢复焦点
  useEffect(() => {
    if (selectedDeviceId && !loading && !selectedDevice) {
      closeModal();
    }
  }, [selectedDeviceId, loading, selectedDevice, closeModal]);

  const handleDeviceRenamed = useCallback((deviceId, savedName) => {
    setDevices((prev) =>
      prev.map((d) => (d?.device_id === deviceId ? { ...d, device_name: savedName } : d)),
    );
  }, []);

  const handleSharesUpdated = useCallback((deviceId, nextGrantees) => {
    setDevices((prev) =>
      prev.map((d) => (d?.device_id === deviceId ? { ...d, shared_with: nextGrantees } : d)),
    );
  }, []);

  const onlineDevices = useMemo(() => devices.filter((d) => d?.online), [devices]);
  const offlineDevices = useMemo(() => devices.filter((d) => !d?.online), [devices]);

  return (
    <div className="devices-page devices-page--embedded">
      <div className="devices-content devices-content--embedded">
        <div className="devices-note" role="note">
          <p className="devices-note-primary">
            各客户端用你的<strong>当前账号</strong>登录并连接后即登记在下表；别人共享给你的设备带 <strong>shared</strong> 标记。点击任意设备卡片可打开配置弹窗。
          </p>
          <p className="devices-note-secondary">
            仅服务端标记 <code>online = true</code> 的设备写入 LLM 上下文，并可供本地工具调用。
          </p>
        </div>

        <div className="devices-toolbar">
          <div>
            在线：<strong>{onlineDevices.length}</strong> / 总计：<strong>{devices.length}</strong>
          </div>
          <div className="devices-toolbar-right">
            <span>更新时间：{lastUpdatedAt ? formatTime(lastUpdatedAt, timeZone) : '—'}</span>
            <button type="button" onClick={() => loadDevices()} className="devices-btn">
              刷新
            </button>
          </div>
        </div>

        {loading ? <div className="devices-loading">加载中...</div> : null}
        {error ? <div className="devices-error">{error}</div> : null}

        {!loading && !error && (
          <div className="devices-list">
            {devices.length === 0 ? (
              <div className="devices-empty">当前没有可见设备。</div>
            ) : (
              [...onlineDevices, ...offlineDevices].map((device) => {
                const workspaceSkills = normalizeWorkspaceSkills(device.workspace_skills);
                const caps = Array.isArray(device.capabilities) ? device.capabilities : [];
                const coreVer = formatCoreVersion(device.core_version);
                const isShared = device.shared === true;
                const granteesCount = Array.isArray(device.shared_with) ? device.shared_with.length : 0;
                const deviceName = device.device_name || device.device_id || 'Unknown Device';

                return (
                  <button
                    key={device.device_id || deviceName}
                    type="button"
                    className={`device-card ${device.online ? 'is-online' : 'is-offline'}`}
                    aria-haspopup="dialog"
                    onClick={(e) => openModal(device.device_id, e.currentTarget)}
                  >
                    <div className="device-card-inner">
                      <header className="device-card-header">
                        <div className="device-card-header-main">
                          <div className="device-card-head-block">
                            <div className="device-card-title-line">
                              <span
                                className={`device-status-dot ${device.online ? 'is-online' : 'is-offline'}`}
                                aria-hidden
                              />
                              <span className="device-card-name" title={deviceName}>
                                {deviceName}
                              </span>
                              {isShared ? (
                                <span
                                  className="device-shared-badge"
                                  title={`由 ${device.owner_user_id || '其他账号'} 共享给你`}
                                >
                                  shared
                                </span>
                              ) : null}
                              <span className={`device-status-text ${device.online ? 'is-online' : 'is-offline'}`}>
                                {device.online ? 'online' : 'offline'}
                              </span>
                            </div>
                            <div className="device-card-core-line">
                              {coreVer ? (
                                <span className="device-core-pill" title="设备上报的 Flops Core 版本">
                                  Core {coreVer}
                                </span>
                              ) : (
                                <span className="device-core-slot" aria-hidden />
                              )}
                            </div>
                          </div>
                          <dl className="device-card-meta-grid">
                            {isShared ? (
                              <div className="device-card-meta-row">
                                <dt>owner</dt>
                                <dd title={device.owner_user_id || ''}>
                                  <code>{device.owner_user_id || '—'}</code>
                                </dd>
                              </div>
                            ) : null}
                            <div className="device-card-meta-row">
                              <dt>device_id</dt>
                              <dd title={device.device_id || ''}>
                                <code>{device.device_id || '—'}</code>
                              </dd>
                            </div>
                            <div className="device-card-meta-row">
                              <dt>heartbeat</dt>
                              <dd>{formatTime(device.last_heartbeat_at, timeZone)}</dd>
                            </div>
                            <div className="device-card-meta-row device-card-meta-row--stretch">
                              <dt>workspace</dt>
                              <dd title={device.workspace_root || ''}>
                                <code>{device.workspace_root || '—'}</code>
                              </dd>
                            </div>
                          </dl>
                        </div>
                      </header>

                      <div className="device-card-summary-bar">
                        <div className="device-card-summary-chips">
                          {!isShared ? (
                            <span className="device-card-summary-chip">已共享 {granteesCount}</span>
                          ) : (
                            <span className="device-card-summary-chip">只读共享</span>
                          )}
                          <span className="device-card-summary-chip">能力 {caps.length}</span>
                          <span className="device-card-summary-chip">技能 {workspaceSkills.length}</span>
                        </div>
                        <span className="device-card-open-hint" aria-hidden="true">
                          配置 <ChevronRight size={13} />
                        </span>
                      </div>
                    </div>
                  </button>
                );
              })
            )}
          </div>
        )}
      </div>

      {selectedDevice ? (
        <DeviceConfigModal
          device={selectedDevice}
          timeZone={timeZone}
          getAuthHeaders={getAuthHeaders}
          onClose={closeModal}
          onRenamed={handleDeviceRenamed}
          onSharesUpdated={handleSharesUpdated}
          onRefresh={() => loadDevices({ silent: true })}
        />
      ) : null}
    </div>
  );
}

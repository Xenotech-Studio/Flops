import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Pencil } from 'lucide-react';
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
  '共享执行端上运行的命令、文件和输出对机器主人可见；加密对话在这台机器上跑后台任务时，该对话的解密密钥会临时保存在这台机器上（仅该对话，不含账号主密钥），机器主人有能力获取它。';

/**
 * 主账号对自己某台执行端的授权管理：列出已授权账号、按账号 ID 授权、逐个撤回。
 * 共享来的设备不渲染本组件（服务端也会拒绝转授）。
 */
function DeviceSharePanel({ device, getAuthHeaders, onChanged }) {
  const grantees = Array.isArray(device?.shared_with) ? device.shared_with : [];
  const [target, setTarget] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const deviceId = String(device?.device_id || '');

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
    try {
      await call('POST', '', { user_id: uid });
      setTarget('');
      setMessage(`已授权给 ${uid}`);
      onChanged?.();
    } catch (e) {
      setMessage(e.message === 'user not found' ? '找不到该账号' : `授权失败：${e.message}`);
    } finally {
      setBusy(false);
    }
  }, [target, busy, call, onChanged]);

  const revoke = useCallback(async (uid) => {
    if (busy) return;
    setBusy(true);
    setMessage('');
    try {
      await call('DELETE', `/${encodeURIComponent(uid)}`);
      setMessage(`已撤回 ${uid} 的授权（对方已启动的后台任务不会被强停）`);
      onChanged?.();
    } catch (e) {
      setMessage(`撤回失败：${e.message}`);
    } finally {
      setBusy(false);
    }
  }, [busy, call, onChanged]);

  return (
    <details className="device-fold">
      <summary className="device-fold-summary">
        <span className="device-fold-summary-label">共享给其他账号</span>
        <span className="device-fold-summary-count">{grantees.length}</span>
      </summary>
      <div className="device-fold-body device-share-body">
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
        {message ? <div className="device-share-message" role="status">{message}</div> : null}
      </div>
    </details>
  );
}

/**
 * 设置弹窗 ·「可用设备」分区：与主界面 Chat 同屏，不重载路由整页。
 */
export function DevicesSettingsPanel() {
  const { getAuthHeaders } = useAuthContext();
  const { timeZone } = useDisplaySettings();
  const [devices, setDevices] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [lastUpdatedAt, setLastUpdatedAt] = useState('');
  const [editingId, setEditingId] = useState('');
  const [draftName, setDraftName] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [editError, setEditError] = useState('');
  const editInputRef = useRef(null);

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
    const timer = setInterval(() => {
      loadDevices({ silent: true });
    }, REFRESH_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [loadDevices]);

  useEffect(() => {
    if (editingId && editInputRef.current) {
      editInputRef.current.focus();
      editInputRef.current.select();
    }
  }, [editingId]);

  /** 编辑中的设备若由在线变离线（轮询发现），自动放弃编辑避免 server 因离线 409 */
  useEffect(() => {
    if (!editingId) return;
    const target = devices.find((d) => d?.device_id === editingId);
    if (!target || !target.online) {
      setEditingId('');
      setDraftName('');
      setEditError('');
    }
  }, [devices, editingId]);

  const startEditDevice = useCallback((device) => {
    if (!device?.online || device?.shared) return;
    setEditingId(device.device_id || '');
    setDraftName(String(device.device_name || ''));
    setEditError('');
  }, []);

  const cancelEditDevice = useCallback(() => {
    setEditingId('');
    setDraftName('');
    setEditError('');
  }, []);

  const submitEditDevice = useCallback(async () => {
    const trimmed = draftName.trim();
    const target = devices.find((d) => d?.device_id === editingId);
    if (!editingId || !target) return;
    if (!trimmed) {
      setEditError('设备名不能为空');
      return;
    }
    if (trimmed.length > 128) {
      setEditError('设备名过长（≤128 字符）');
      return;
    }
    if (trimmed === String(target.device_name || '')) {
      cancelEditDevice();
      return;
    }
    setSubmitting(true);
    setEditError('');
    try {
      const response = await fetch(`${API_BASE}/local_executor/devices/${encodeURIComponent(editingId)}`, {
        method: 'PATCH',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ device_name: trimmed }),
      });
      if (!response.ok) {
        let detail = `HTTP ${response.status}`;
        try {
          const errPayload = await response.json();
          if (errPayload && typeof errPayload.detail === 'string') detail = errPayload.detail;
        } catch (_) {
          /* ignore */
        }
        setEditError(detail);
        return;
      }
      const payload = await response.json();
      const savedName = String(payload?.device_name || trimmed);
      setDevices((prev) =>
        prev.map((d) => (d?.device_id === editingId ? { ...d, device_name: savedName } : d)),
      );
      setEditingId('');
      setDraftName('');
    } catch (e) {
      setEditError(e.message || String(e));
    } finally {
      setSubmitting(false);
    }
  }, [draftName, devices, editingId, getAuthHeaders, cancelEditDevice]);

  const onlineDevices = useMemo(() => devices.filter((d) => d?.online), [devices]);
  const offlineDevices = useMemo(() => devices.filter((d) => !d?.online), [devices]);

  return (
    <div className="devices-page devices-page--embedded">
      <div className="devices-content devices-content--embedded">
        <div className="devices-note" role="note">
          <p className="devices-note-primary">
            各客户端用你的<strong>当前账号</strong>登录并连接后即登记在下表；别人共享给你的设备带 <strong>shared</strong> 标记。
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
              <div className="devices-empty">当前没有可见执行器。</div>
            ) : (
              [...onlineDevices, ...offlineDevices].map((device) => {
                const workspaceSkills = normalizeWorkspaceSkills(device.workspace_skills);
                const caps = Array.isArray(device.capabilities) ? device.capabilities : [];
                const coreVer = formatCoreVersion(device.core_version);
                const isShared = device.shared === true;
                const canEditName = device.online && !isShared;

                return (
                  <div
                    key={device.device_id || Math.random()}
                    className={`device-card ${device.online ? 'is-online' : 'is-offline'}`}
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
                              {editingId === device.device_id ? (
                                <input
                                  ref={editInputRef}
                                  type="text"
                                  className="device-card-name-input"
                                  value={draftName}
                                  maxLength={128}
                                  disabled={submitting}
                                  onChange={(e) => setDraftName(e.target.value)}
                                  onKeyDown={(e) => {
                                    if (e.key === 'Enter') {
                                      e.preventDefault();
                                      submitEditDevice();
                                    } else if (e.key === 'Escape') {
                                      e.preventDefault();
                                      cancelEditDevice();
                                    }
                                  }}
                                  onBlur={() => {
                                    if (!submitting) submitEditDevice();
                                  }}
                                  aria-label="设备名"
                                />
                              ) : (
                                <span
                                  className={`device-card-name${canEditName ? ' is-editable' : ''}`}
                                  title={canEditName ? '双击编辑设备名' : (device.device_name || '')}
                                  onDoubleClick={() => startEditDevice(device)}
                                >
                                  {device.device_name || device.device_id || 'Unknown Device'}
                                </span>
                              )}
                              {isShared ? (
                                <span
                                  className="device-shared-badge"
                                  title={`由 ${device.owner_user_id || '其他账号'} 共享给你`}
                                >
                                  shared
                                </span>
                              ) : null}
                              {canEditName && editingId !== device.device_id ? (
                                <button
                                  type="button"
                                  className="device-card-name-edit-btn"
                                  onClick={() => startEditDevice(device)}
                                  aria-label="编辑设备名"
                                  title="编辑设备名"
                                >
                                  <Pencil size={12} aria-hidden="true" />
                                </button>
                              ) : null}
                              <span className={`device-status-text ${device.online ? 'is-online' : 'is-offline'}`}>
                                {device.online ? 'online' : 'offline'}
                              </span>
                            </div>
                            {editingId === device.device_id && editError ? (
                              <div className="device-card-name-edit-error" role="alert">
                                {editError}
                              </div>
                            ) : null}
                            <div className="device-card-core-line">
                              {coreVer ? (
                                <span className="device-core-pill" title="执行端上报的 Flops Core 版本">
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

                      {isShared ? (
                        <div className="device-shared-notice" role="note">
                          {device.key_custody_notice || SHARE_NOTICE_FALLBACK}
                        </div>
                      ) : null}
                      <div className="device-card-folds">
                        {!isShared ? (
                          <DeviceSharePanel
                            device={device}
                            getAuthHeaders={getAuthHeaders}
                            onChanged={() => loadDevices({ silent: true })}
                          />
                        ) : null}
                        <details className="device-fold">
                          <summary className="device-fold-summary">
                            <span className="device-fold-summary-label">能力</span>
                            <span className="device-fold-summary-count">{caps.length}</span>
                          </summary>
                          <div className="device-fold-body">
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
                          </div>
                        </details>

                        <details className="device-fold">
                          <summary className="device-fold-summary">
                            <span className="device-fold-summary-label">工作区技能</span>
                            <span className="device-fold-summary-count">{workspaceSkills.length}</span>
                          </summary>
                          <div className="device-fold-body">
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
                          </div>
                        </details>
                      </div>
                    </div>
                  </div>
                );
              })
            )}
          </div>
        )}
      </div>
    </div>
  );
}

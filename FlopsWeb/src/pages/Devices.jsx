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
    if (!device?.online) return;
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
            各客户端用你的<strong>当前账号</strong>登录并连接后即登记在下表，仅属于你本人。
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
                                  className={`device-card-name${device.online ? ' is-editable' : ''}`}
                                  title={device.online ? '双击编辑设备名' : (device.device_name || '')}
                                  onDoubleClick={() => startEditDevice(device)}
                                >
                                  {device.device_name || device.device_id || 'Unknown Device'}
                                </span>
                              )}
                              {device.online && editingId !== device.device_id ? (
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

                      <div className="device-card-folds">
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

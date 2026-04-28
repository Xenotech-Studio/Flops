import { useCallback, useEffect, useMemo, useState } from 'react';
import { useAuthContext } from '../userSystem/app/index.js';
import './Devices.css';

const API_BASE = '/api';
const REFRESH_INTERVAL_MS = 3000;

/** 执行端 capability 与友好名称 */
const CAPABILITY_LABELS = {
  'executor.command.exec': { label: '执行命令' },
  'executor.files.list': { label: '列出文件' },
  'executor.files.read': { label: '读取文件' },
  'executor.project.run_summary': { label: '项目运行摘要' },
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

function formatTime(raw) {
  if (!raw) return '—';
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) return String(raw);
  return date.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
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
  const [devices, setDevices] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [lastUpdatedAt, setLastUpdatedAt] = useState('');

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
            <span>更新时间：{lastUpdatedAt ? formatTime(lastUpdatedAt) : '—'}</span>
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
                              <span className="device-card-name" title={device.device_name || ''}>
                                {device.device_name || device.device_id || 'Unknown Device'}
                              </span>
                              <span className={`device-status-text ${device.online ? 'is-online' : 'is-offline'}`}>
                                {device.online ? 'online' : 'offline'}
                              </span>
                            </div>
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
                              <dd>{formatTime(device.last_heartbeat_at)}</dd>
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

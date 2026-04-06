import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import AccountMenu from '../components/AccountMenu';
import './Devices.css';

const API_BASE = '/api';
const REFRESH_INTERVAL_MS = 3000;

/** 执行端 capability 与友好名称、是否视为「Cursor 支持」 */
const CAPABILITY_LABELS = {
  'executor.command.exec': { label: '执行命令', cursorRelated: false },
  'executor.files.list': { label: '列出文件', cursorRelated: false },
  'executor.files.read': { label: '读取文件', cursorRelated: false },
  'executor.project.run_summary': { label: '项目运行摘要', cursorRelated: false },
  'executor.skills.install': { label: '安装 Skill', cursorRelated: false },
  'executor.skills.invoke': { label: '激活 Skill', cursorRelated: false },
  'executor.cursor.agent': { label: 'Cursor Agent', cursorRelated: true },
};

function getCapabilityLabel(cap) {
  return CAPABILITY_LABELS[cap]?.label ?? cap;
}

function isCursorCapability(cap) {
  return CAPABILITY_LABELS[cap]?.cursorRelated === true;
}

function formatTime(raw) {
  if (!raw) return '-';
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

export default function Devices() {
  const navigate = useNavigate();
  const { user, getAuthHeaders, logout } = useAuthContext();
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
    <div className="devices-page">
      <div className="devices-header">
        <h2>设备可见性</h2>
        <div className="devices-header-actions">
          <button onClick={() => navigate('/')} className="devices-btn">返回聊天</button>
          <AccountMenu user={user} onLogout={logout} className="devices-account-menu" />
        </div>
      </div>

      <div className="devices-content">
        <div className="devices-note">
          仅 <code>online = true</code> 的设备会被注入 LLM 上下文并可被本地工具调用。
        </div>

        <div className="devices-toolbar">
        <div>
          在线：<strong>{onlineDevices.length}</strong> / 总计：<strong>{devices.length}</strong>
        </div>
        <div className="devices-toolbar-right">
          <span>更新时间：{lastUpdatedAt ? formatTime(lastUpdatedAt) : '-'}</span>
          <button onClick={() => loadDevices()} className="devices-btn">刷新</button>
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
              return (
              <div
                key={device.device_id || Math.random()}
                className={`device-card ${device.online ? 'is-online' : 'is-offline'}`}
              >
                <div className="device-title-row">
                  <div className="device-title">{device.device_name || device.device_id || 'Unknown Device'}</div>
                  <span className={`device-badge ${device.online ? 'is-online' : 'is-offline'}`}>
                    {device.online ? 'online' : 'offline'}
                  </span>
                </div>
                <div className="device-meta">device_id: {device.device_id || '-'}</div>
                <div className="device-meta">workspace_root: {device.workspace_root || '-'}</div>
                <div className="device-meta">last_heartbeat_at: {formatTime(device.last_heartbeat_at)}</div>
                <div className="device-capabilities-section">
                  <div className="device-capabilities-title">
                    {device.online ? '本机上报的能力（可被调用的本地工具）' : '上次上报的能力'}
                  </div>
                  {Array.isArray(device.capabilities) && device.capabilities.length > 0 ? (
                    <div className="device-capabilities-list">
                      {device.capabilities.map((cap) => (
                        <span
                          key={cap}
                          className={`device-capability-chip ${isCursorCapability(cap) ? 'is-cursor' : ''}`}
                          title={cap}
                        >
                          {getCapabilityLabel(cap)}
                        </span>
                      ))}
                    </div>
                  ) : (
                    <div className="device-meta">无</div>
                  )}
                </div>
                <div className="device-skills-section">
                  <div className="device-skills-title">
                    {device.online
                      ? '工作区技能（workspace_skills，本机扫描 .flops/skills/ 与 skills/ 上报）'
                      : '工作区技能（上次同步；离线后可能过时）'}
                  </div>
                  {workspaceSkills.length > 0 ? (
                    <ul className="device-skills-list">
                      {workspaceSkills.map((sk) => (
                        <li key={sk.skill_slug} className="device-skill-item">
                          <span className="device-skill-slug">{sk.skill_slug}</span>
                          {sk.description ? (
                            <span className="device-skill-desc" title={sk.description}>
                              {sk.description}
                            </span>
                          ) : null}
                          {sk.skill_md_relative ? (
                            <code className="device-skill-path">{sk.skill_md_relative}</code>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <div className="device-meta">无</div>
                  )}
                </div>
                <div className="device-cursor-status">
                  {Array.isArray(device.capabilities) && device.capabilities.includes('executor.cursor.agent')
                    ? '✅ 支持 Cursor Agent（可使用 local_cursor_agent 工具）'
                    : '❌ 不支持 Cursor Agent（需在本机安装 Cursor CLI 并保持执行端在线）'}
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


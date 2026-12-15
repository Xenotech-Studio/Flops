import { useCallback } from 'react';
import { DeviceManagementView, useTopBarWidgets } from '../flops-chat-ui';
import { useAuthContext } from '../userSystem/app/index.js';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import { formatUserDateTime } from '../utils/userTime.js';
import { peekUserInfo, requestUserInfo } from '../userSystem/utils/userInfoCache.js';

const API_BASE = '/api';
const REFRESH_INTERVAL_MS = 3000;

/**
 * 设置弹窗 ·「设备管理」分区：
 * 复用 flops-chat-ui 共享的 DeviceManagementView，与 Desktop 端保持完全一致的外观与交互；
 * 本组件仅负责适配 Web 的鉴权请求头、REST 接口与用户时区格式化。
 */
export function DevicesSettingsPanel({ pollIntervalMs = REFRESH_INTERVAL_MS } = {}) {
  const { getAuthHeaders } = useAuthContext();
  const { timeZone } = useDisplaySettings();
  const topBarWidgets = useTopBarWidgets();

  const loadDevices = useCallback(async () => {
    const response = await fetch(`${API_BASE}/local_executor/devices`, {
      headers: getAuthHeaders(),
    });
    if (!response.ok) {
      const text = await response.text();
      throw new Error(text || `HTTP ${response.status}`);
    }
    const payload = await response.json();
    return Array.isArray(payload?.devices) ? payload.devices : [];
  }, [getAuthHeaders]);

  const renameDevice = useCallback(async (deviceId, nextName) => {
    const response = await fetch(`${API_BASE}/local_executor/devices/${encodeURIComponent(deviceId)}`, {
      method: 'PATCH',
      headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
      body: JSON.stringify({ device_name: nextName }),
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
    if (payload && typeof payload === 'object' && payload.shared === true) {
      return {
        device_name: String(payload.device_name ?? ''),
        personal_device_name: String(payload.personal_device_name ?? ''),
        owner_device_name: String(payload.owner_device_name ?? ''),
      };
    }
    return String(payload?.device_name || nextName);
  }, [getAuthHeaders]);

  const callShare = useCallback(async (deviceId, method, suffix, body) => {
    const response = await fetch(
      `${API_BASE}/local_executor/devices/${encodeURIComponent(deviceId)}/shares${suffix}`,
      {
        method,
        headers: { ...getAuthHeaders(), ...(body ? { 'Content-Type': 'application/json' } : {}) },
        body: body ? JSON.stringify(body) : undefined,
      },
    );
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
  }, [getAuthHeaders]);

  const grantShare = useCallback(async (deviceId, userId) => {
    const payload = await callShare(deviceId, 'POST', '', { user_id: userId });
    return payload?.grantee && typeof payload.grantee === 'object' ? payload.grantee : undefined;
  }, [callShare]);

  const revokeShare = useCallback(async (deviceId, userId) => {
    await callShare(deviceId, 'DELETE', `/${encodeURIComponent(userId)}`);
  }, [callShare]);

  const formatTime = useCallback((raw) => {
    return formatUserDateTime(raw, timeZone, {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    }) || (raw ? String(raw) : '—');
  }, [timeZone]);

  return (
    <DeviceManagementView
      loadDevices={loadDevices}
      peekUserInfo={peekUserInfo}
      requestUserInfo={requestUserInfo}
      renameDevice={renameDevice}
      grantShare={grantShare}
      revokeShare={revokeShare}
      shareSupported
      formatTime={formatTime}
      pollIntervalMs={pollIntervalMs}
      isPerformanceWidgetActive={topBarWidgets?.isPerformanceWidgetEnabled}
      onTogglePerformanceWidget={topBarWidgets?.togglePerformanceWidget}
      embedded
    />
  );
}

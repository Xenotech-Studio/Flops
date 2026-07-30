import { useCallback, useEffect, useRef, useState } from 'react';

import { useAuthContext } from '../userSystem/app/context.jsx';
import { getAccessToken } from '../userSystem/app/utils.js';
import { beaconPing, beaconLeave } from './beacon';

/**
 * Beacon presence 上报器（Web，无渲染，headless）。
 *
 * 登录（有 session）时每 30s 心跳一次刷新 75s TTL —— 记录还活着 == 本 tab 在线。
 * Page Visibility 变化即时补一拍更新 state（visible/hidden）；离开（onpagehide）用
 * fetch keepalive 走 /leave 干净下线（带 Bearer 头，即时生效，见下方注释）。
 *
 * device_id 铸一次存 localStorage（跨刷新稳定）：`web_<uuid>`。device_name 取 localStorage
 * 的 `deviceName`，缺省 "Web"（每拍现取，用户改名后无需刷新即生效）。
 */

const PLATFORM = 'web';
const HEARTBEAT_MS = 30000;

const DEVICE_ID_KEY = 'beaconDeviceId';
const DEVICE_NAME_KEY = 'deviceName';

function randomUuid() {
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID();
    }
  } catch (_e) {
    /* fall through */
  }
  return `${Date.now().toString(16)}-${Math.floor(Math.random() * 1e12).toString(16)}`;
}

/** 读回已铸的 device_id，没有就生成 `web_<uuid>` 写回 localStorage。 */
function mintDeviceId() {
  try {
    const existing = String(localStorage.getItem(DEVICE_ID_KEY) || '').trim();
    if (existing) return existing;
  } catch (_e) {
    /* localStorage 不可用（隐私模式）：退回临时 id，本次会话内稳定即可 */
  }
  const id = `${PLATFORM}_${randomUuid()}`;
  try {
    localStorage.setItem(DEVICE_ID_KEY, id);
  } catch (_e) {
    /* ignore */
  }
  return id;
}

function readDeviceName() {
  try {
    return String(localStorage.getItem(DEVICE_NAME_KEY) || '').trim() || 'Web';
  } catch (_e) {
    return 'Web';
  }
}

function currentVisibilityState() {
  return typeof document !== 'undefined' && document.visibilityState === 'hidden'
    ? 'hidden'
    : 'visible';
}

export default function BeaconReporter() {
  const { authenticated } = useAuthContext();

  // deviceId 铸一次即定；useState 惰性初始化只跑一遍，避免每次渲染重读/重写 localStorage。
  const [deviceId] = useState(mintDeviceId);

  // authenticated 经 ref 读取：visibilitychange 回调据此决定要不要 ping，但不重挂监听。
  const authRef = useRef(authenticated);
  authRef.current = authenticated;

  const doPing = useCallback(
    (stateOverride) => {
      const token = getAccessToken();
      if (!token) return; // 未登录 == 不在线，不上报
      beaconPing({
        baseUrl: '', // Web 与 API 同源，相对路径即可
        token,
        deviceId,
        platform: PLATFORM,
        deviceName: readDeviceName(),
        state: stateOverride || currentVisibilityState(),
      }).catch(() => {});
    },
    [deviceId],
  );

  // 心跳：随登录而起、登出而停。
  useEffect(() => {
    if (!authenticated) return undefined;
    doPing(); // 立即打一拍，不等首个 30s
    const timer = setInterval(() => doPing(), HEARTBEAT_MS);
    return () => clearInterval(timer);
  }, [authenticated, doPing]);

  // Page Visibility：切前/后台即时补一拍，state = visible/hidden。
  useEffect(() => {
    const onVisibilityChange = () => {
      if (!authRef.current) return;
      doPing(currentVisibilityState());
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => document.removeEventListener('visibilitychange', onVisibilityChange);
  }, [doPing]);

  // 关页/前进后退缓存：fetch keepalive 走 /leave 干净下线，即时生效（无需等 75s TTL 过期）。
  // 不用 navigator.sendBeacon —— 它加不了 Authorization 头，而 /leave 依赖 Bearer 鉴权
  // （不带头必 401）；fetch 能带 token，keepalive:true 让请求在页面卸载后仍完成。
  // pagehide 比 unload 更可靠（含 bfcache）。
  useEffect(() => {
    const onPageHide = () => {
      const token = getAccessToken();
      if (!token) return; // 未登录：没上报过，也无从 leave
      beaconLeave({ baseUrl: '', token, deviceId }).catch(() => {});
    };
    window.addEventListener('pagehide', onPageHide);
    return () => window.removeEventListener('pagehide', onPageHide);
  }, [deviceId]);

  return null;
}

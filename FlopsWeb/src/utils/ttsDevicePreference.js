import { createBrowserDeviceIdGetter } from '../flowdoc-editor-core/browserDeviceIdentity.js';

/**
 * 本机（当前浏览器）朗读偏好键：per-device 独立存储，不读取/写入账号级 layout-preferences.tts_autoplay，
 * 也不复用曾被账号偏好覆盖过的旧缓存键 `flops_tts_autoplay`。默认关闭。
 */
export const TTS_DEVICE_ENABLED_KEY = 'flops_tts_device_enabled';

const _getBrowserDeviceId = createBrowserDeviceIdGetter();

export function getVoiceDeviceId() {
  return _getBrowserDeviceId();
}

export function readLocalTtsEnabled(storage = globalThis.window?.localStorage) {
  try {
    return storage?.getItem(TTS_DEVICE_ENABLED_KEY) === 'on';
  } catch {
    return false;
  }
}

export function writeLocalTtsEnabled(enabled, storage = globalThis.window?.localStorage) {
  const next = Boolean(enabled);
  try {
    storage?.setItem(TTS_DEVICE_ENABLED_KEY, next ? 'on' : 'off');
  } catch {
    /* localStorage 不可用：仅本次会话生效 */
  }
  return next;
}

/** 同步同浏览器多标签页的本机朗读开关变化。 */
export function subscribeLocalTtsEnabled(onChange, targetWindow = globalThis.window) {
  if (!targetWindow || typeof targetWindow.addEventListener !== 'function') {
    return () => {};
  }
  const onStorage = (ev) => {
    if (!ev || ev.key === null || ev.key === TTS_DEVICE_ENABLED_KEY) {
      onChange(readLocalTtsEnabled(targetWindow.localStorage));
    }
  };
  targetWindow.addEventListener('storage', onStorage);
  return () => {
    targetWindow.removeEventListener('storage', onStorage);
  };
}

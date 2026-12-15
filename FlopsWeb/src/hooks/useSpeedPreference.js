import { useEffect, useMemo, useSyncExternalStore } from 'react';

const STORAGE_PREFIX = 'flops_speed_preference:v1:';
const SPEED_MODES = ['fast', 'ultrafast'];
const SPEED_PREFERENCES = ['standard', 'fast', 'ultrafast'];
const idOf = (value) => (typeof value === 'string' ? value.trim() : '');

function serviceAddress(apiBase) {
  try {
    if (!idOf(apiBase)) return '';
    return new URL(apiBase, window.location.origin).href.replace(/\/+$/, '');
  } catch {
    return '';
  }
}

/** 纯状态派生：与思考强度分离，仅在同 (user, conv, fullModelId) 的已存加速档被移除时暴露明确不可用态。 */
export function resolveSpeedPreferenceState({ saved, supportedSpeedModes }) {
  const validSaved = SPEED_PREFERENCES.includes(saved) ? saved : null;
  if (!validSaved || validSaved === 'standard') {
    return {
      speedPreference: 'standard',
      unavailableSpeedPreference: null,
    };
  }
  if (supportedSpeedModes == null) {
    // 目录尚未加载或旧后端无 model_speed_modes：保持保守标准，不覆写本地记录。
    return {
      speedPreference: 'standard',
      unavailableSpeedPreference: null,
    };
  }
  if (Array.isArray(supportedSpeedModes) && supportedSpeedModes.includes(validSaved)) {
    return {
      speedPreference: validSaved,
      unavailableSpeedPreference: null,
    };
  }
  return {
    speedPreference: 'standard',
    unavailableSpeedPreference: validSaved,
  };
}

/** 沿用 Web 偏好的 localStorage；与 thinking_strength 完全独立。
 *  每个身份持有独立内存缓存，草稿不落盘，完整模型 ID（含 owner）不做 marketIdOf 转换。 */
function createSpeedPreferences(apiBase, userId) {
  const service = serviceAddress(apiBase);
  const user = idOf(userId);
  const values = new Map();
  const draft = new Map();
  const listeners = new Set();
  const notify = () => listeners.forEach((listener) => listener());
  const keyFor = (conversationId, modelId) =>
    JSON.stringify([service, user, conversationId, modelId]);

  function remember(conversationId, modelId, value) {
    const key = keyFor(conversationId, modelId);
    values.set(key, value);
    // 无有效身份 / 服务地址时绝不降级到全局存储键。
    if (!service || !user) return;
    try {
      if (value === 'standard') {
        window.localStorage.removeItem(STORAGE_PREFIX + key);
      } else {
        window.localStorage.setItem(STORAGE_PREFIX + key, value);
      }
    } catch { /* quota / private mode: keep the in-memory selection */ }
  }

  return {
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    read(conversationId, modelId) {
      const model = idOf(modelId);
      const cid = idOf(conversationId);
      if (!model) return null;
      if (!cid) return draft.get(model) ?? null;
      const key = keyFor(cid, model);
      if (values.has(key)) return values.get(key);
      if (!service || !user) return null;
      try {
        const value = window.localStorage.getItem(STORAGE_PREFIX + key);
        return SPEED_PREFERENCES.includes(value) ? value : null;
      } catch {
        return null;
      }
    },
    select(conversationId, modelId, value) {
      const model = idOf(modelId);
      const cid = idOf(conversationId);
      if (!model || !SPEED_PREFERENCES.includes(value)) return;
      if (cid) remember(cid, model, value);
      else if (value === 'standard') draft.delete(model);
      else draft.set(model, value);
      notify();
    },
    adoptDraft(conversationId) {
      const cid = idOf(conversationId);
      if (!cid) return;
      for (const [model, value] of draft) remember(cid, model, value);
      notify();
    },
    clearDraft() {
      if (!draft.size) return;
      draft.clear();
      notify();
    },
  };
}

/** 速度偏好（standard / fast / ultrafast）：按 (service, userId, conversationId, fullModelId) 独立保存。 */
export function useSpeedPreference({
  apiBase, userId, conversationId, modelId, supportedSpeedModes,
}) {
  const preferences = useMemo(() => createSpeedPreferences(apiBase, userId), [apiBase, userId]);
  const saved = useSyncExternalStore(
    preferences.subscribe,
    () => preferences.read(conversationId, modelId),
    () => null,
  );

  useEffect(() => {
    if (conversationId) preferences.clearDraft();
  }, [preferences, conversationId]);

  const { speedPreference, unavailableSpeedPreference } = resolveSpeedPreferenceState({
    saved,
    supportedSpeedModes,
  });

  return {
    speedPreference,
    unavailableSpeedPreference,
    setSpeedPreference(value) {
      if (value === 'standard') {
        preferences.select(conversationId, modelId, 'standard');
        return;
      }
      if (SPEED_MODES.includes(value) && Array.isArray(supportedSpeedModes) && supportedSpeedModes.includes(value)) {
        preferences.select(conversationId, modelId, value);
      }
    },
    adoptDraftSpeedPreference(newConversationId) {
      if (!conversationId) preferences.adoptDraft(newConversationId);
    },
  };
}

import { useEffect, useMemo, useSyncExternalStore } from 'react';

const STORAGE_PREFIX = 'flops_thinking_strength:v1:';
const STRENGTHS = ['adaptive', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'enabled', 'disabled'];
const idOf = (value) => typeof value === 'string' ? value.trim() : '';

function serviceAddress(apiBase) {
  try {
    if (!idOf(apiBase)) return '';
    return new URL(apiBase, window.location.origin).href.replace(/\/+$/, '');
  } catch {
    return '';
  }
}

/** 沿用 Web 偏好的 localStorage；失败只影响持久化，不影响本次聊天。
 * 每个身份持有独立内存缓存，草稿不落盘，完整模型 ID（含 owner）不做 marketIdOf 转换。 */
function createPreferences(apiBase, userId) {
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
      window.localStorage.setItem(STORAGE_PREFIX + key, value);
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
        return STRENGTHS.includes(value) ? value : null;
      } catch {
        return null;
      }
    },
    select(conversationId, modelId, value) {
      const model = idOf(modelId);
      const cid = idOf(conversationId);
      if (!model || !STRENGTHS.includes(value)) return;
      if (cid) remember(cid, model, value);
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

/** 只由 Picker 的显式选择写偏好。目录缺失时保留选择；明确不支持时仅派生合法回退。 */
export function useThinkingStrength({
  apiBase, userId, conversationId, modelId, supportedStrengths, defaultStrength,
}) {
  const preferences = useMemo(() => createPreferences(apiBase, userId), [apiBase, userId]);
  const selected = useSyncExternalStore(
    preferences.subscribe,
    () => preferences.read(conversationId, modelId),
    () => null,
  );

  useEffect(() => {
    // 只允许创建接口显式承接草稿；打开已有会话或回到首页均不能复用上次草稿。
    if (conversationId) preferences.clearDraft();
  }, [preferences, conversationId]);

  const thinkingStrength = selected && (
    supportedStrengths == null || supportedStrengths.includes(selected)
  ) ? selected : defaultStrength;

  return {
    thinkingStrength,
    setThinkingStrength(value) {
      if (supportedStrengths?.includes(value)) preferences.select(conversationId, modelId, value);
    },
    adoptDraftThinkingStrength(newConversationId) {
      if (!conversationId) preferences.adoptDraft(newConversationId);
    },
  };
}

import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import { useAuthContext } from '../userSystem/app/index.js';
import { normalizeUsageCurrencyMode } from '../constants/pricingDisplay.js';

const DisplaySettingsContext = createContext(null);

const API_PREFS = '/api/user/layout-preferences';

export function DisplaySettingsProvider({ children }) {
  const { token, getAuthHeaders } = useAuthContext();
  const [showTokenUsageInChat, setShowTokenUsageInChatState] = useState(true);
  const [usageCurrencyDisplay, setUsageCurrencyDisplayState] = useState(() => normalizeUsageCurrencyMode());
  const [prefsLoaded, setPrefsLoaded] = useState(false);

  useEffect(() => {
    if (!token) {
      setShowTokenUsageInChatState(true);
      setUsageCurrencyDisplayState(normalizeUsageCurrencyMode());
      setPrefsLoaded(true);
      return;
    }
    let cancelled = false;
    setPrefsLoaded(false);
    (async () => {
      try {
        const r = await fetch(API_PREFS, { headers: getAuthHeaders() });
        if (!r.ok) return;
        const prefs = await r.json();
        if (!cancelled && typeof prefs === 'object' && prefs !== null) {
          if (typeof prefs.show_token_usage_in_chat === 'boolean') {
            setShowTokenUsageInChatState(prefs.show_token_usage_in_chat);
          }
          if (prefs.usage_currency_display != null) {
            setUsageCurrencyDisplayState(normalizeUsageCurrencyMode(prefs.usage_currency_display));
          }
        }
      } catch {
        /* keep default */
      } finally {
        if (!cancelled) setPrefsLoaded(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [token, getAuthHeaders]);

  const setShowTokenUsageInChat = useCallback(
    async (value) => {
      const next = !!value;
      setShowTokenUsageInChatState(next);
      if (!token) return;
      try {
        await fetch(API_PREFS, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ show_token_usage_in_chat: next }),
        });
      } catch {
        /* ignore */
      }
    },
    [token, getAuthHeaders],
  );

  const setUsageCurrencyDisplay = useCallback(
    async (value) => {
      const next = normalizeUsageCurrencyMode(value);
      setUsageCurrencyDisplayState(next);
      if (!token) return;
      try {
        await fetch(API_PREFS, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ usage_currency_display: next }),
        });
      } catch {
        /* ignore */
      }
    },
    [token, getAuthHeaders],
  );

  const value = useMemo(
    () => ({
      showTokenUsageInChat,
      setShowTokenUsageInChat,
      usageCurrencyDisplay,
      setUsageCurrencyDisplay,
      prefsLoaded,
    }),
    [showTokenUsageInChat, setShowTokenUsageInChat, usageCurrencyDisplay, setUsageCurrencyDisplay, prefsLoaded],
  );

  return <DisplaySettingsContext.Provider value={value}>{children}</DisplaySettingsContext.Provider>;
}

// Hook 与 Provider 同文件导出会触发 react-refresh；此处仅 hook 需与 context 共存。
// eslint-disable-next-line react-refresh/only-export-components -- hook pairs with Provider
export function useDisplaySettings() {
  const ctx = useContext(DisplaySettingsContext);
  if (!ctx) {
    throw new Error('useDisplaySettings must be used within DisplaySettingsProvider');
  }
  return ctx;
}

import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import { useAuthContext } from '../userSystem/app/index.js';
import { normalizeUsageCurrencyMode } from '../constants/pricingDisplay.js';
import {
  applyColorThemeToDocument,
  normalizeColorThemeMode,
  readStoredColorThemeMode,
  resolveEffectiveTheme,
  writeStoredColorThemeMode,
} from '../utils/colorTheme.js';

const DisplaySettingsContext = createContext(null);

const API_PREFS = '/api/user/layout-preferences';

export function DisplaySettingsProvider({ children }) {
  const { token, getAuthHeaders } = useAuthContext();
  const [showTokenUsageInChat, setShowTokenUsageInChatState] = useState(true);
  const [hideShortThinking, setHideShortThinkingState] = useState(true);
  const [usageCurrencyDisplay, setUsageCurrencyDisplayState] = useState(() => normalizeUsageCurrencyMode());
  const [colorThemeMode, setColorThemeModeState] = useState(() => readStoredColorThemeMode());
  const [prefsLoaded, setPrefsLoaded] = useState(false);

  const fetchPrefs = useCallback(async () => {
    if (!token) {
      setShowTokenUsageInChatState(true);
      setHideShortThinkingState(true);
      setUsageCurrencyDisplayState(normalizeUsageCurrencyMode());
      setColorThemeModeState(readStoredColorThemeMode());
      setPrefsLoaded(true);
      return;
    }
    setPrefsLoaded(false);
    try {
      const r = await fetch(API_PREFS, { headers: getAuthHeaders() });
      if (!r.ok) return;
      const prefs = await r.json();
      if (typeof prefs === 'object' && prefs !== null) {
        if (typeof prefs.show_token_usage_in_chat === 'boolean') {
          setShowTokenUsageInChatState(prefs.show_token_usage_in_chat);
        }
        if (typeof prefs.hide_short_thinking === 'boolean') {
          setHideShortThinkingState(prefs.hide_short_thinking);
        }
        if (prefs.usage_currency_display != null) {
          setUsageCurrencyDisplayState(normalizeUsageCurrencyMode(prefs.usage_currency_display));
        }
        if (prefs.color_theme != null) {
          const next = normalizeColorThemeMode(prefs.color_theme);
          setColorThemeModeState(next);
          writeStoredColorThemeMode(next);
        }
      }
    } catch {
      /* keep default */
    } finally {
      setPrefsLoaded(true);
    }
  }, [token, getAuthHeaders]);

  useEffect(() => {
    fetchPrefs();
  }, [fetchPrefs]);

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

  const setHideShortThinking = useCallback(
    async (value) => {
      const next = !!value;
      setHideShortThinkingState(next);
      if (!token) return;
      try {
        await fetch(API_PREFS, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ hide_short_thinking: next }),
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

  const setColorThemeMode = useCallback(
    async (value) => {
      const next = writeStoredColorThemeMode(value);
      // 在 React 重渲染之前先翻 data-theme，避免 useLayoutEffect
      // 被 Chat→VirtualMessageList 整树重渲染堵在后面
      applyColorThemeToDocument(resolveEffectiveTheme(next));
      setColorThemeModeState(next);
      if (!token) return;
      try {
        await fetch(API_PREFS, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ color_theme: next }),
        });
      } catch {
        /* ignore */
      }
    },
    [token, getAuthHeaders],
  );

  const resolvedColorTheme = useMemo(
    () => resolveEffectiveTheme(colorThemeMode),
    [colorThemeMode],
  );

  const value = useMemo(
    () => ({
      showTokenUsageInChat,
      setShowTokenUsageInChat,
      hideShortThinking,
      setHideShortThinking,
      usageCurrencyDisplay,
      setUsageCurrencyDisplay,
      colorThemeMode,
      setColorThemeMode,
      resolvedColorTheme,
      prefsLoaded,
      refreshPrefs: fetchPrefs,
    }),
    [
      showTokenUsageInChat,
      setShowTokenUsageInChat,
      hideShortThinking,
      setHideShortThinking,
      usageCurrencyDisplay,
      setUsageCurrencyDisplay,
      colorThemeMode,
      setColorThemeMode,
      resolvedColorTheme,
      prefsLoaded,
    ],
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

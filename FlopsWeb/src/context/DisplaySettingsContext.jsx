import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import { useAuthContext } from '../userSystem/app/index.js';
import { normalizeUsageCurrencyMode } from '../constants/pricingDisplay.js';
import {
  COLOR_THEME_DARK,
  COLOR_THEME_LIGHT,
  COLOR_THEME_SYSTEM,
  applyColorThemeToDocument,
  getSystemPrefersDark,
  normalizeColorThemeMode,
  readStoredColorThemeMode,
  resolveEffectiveTheme,
  writeStoredColorThemeMode,
} from '../utils/colorTheme.js';

const DisplaySettingsContext = createContext(null);

const API_PREFS = '/api/user/layout-preferences';

// TTS 语音自动播放开关：后端用户偏好为准，localStorage 仅作离线/首帧缓存。默认关闭。
const TTS_AUTOPLAY_CACHE_KEY = 'flops_tts_autoplay';
function readCachedTtsAutoplay() {
  try {
    return window.localStorage?.getItem(TTS_AUTOPLAY_CACHE_KEY) === 'on';
  } catch {
    return false;
  }
}
function writeCachedTtsAutoplay(enabled) {
  try {
    window.localStorage?.setItem(TTS_AUTOPLAY_CACHE_KEY, enabled ? 'on' : 'off');
  } catch {
    /* localStorage 不可用：仅本次会话生效 */
  }
}

export function DisplaySettingsProvider({ children }) {
  const { token, getAuthHeaders } = useAuthContext();
  const [showTokenUsageInChat, setShowTokenUsageInChatState] = useState(true);
  const [hideShortThinking, setHideShortThinkingState] = useState(true);
  const [usageCurrencyDisplay, setUsageCurrencyDisplayState] = useState(() => normalizeUsageCurrencyMode());
  const [colorThemeMode, setColorThemeModeState] = useState(() => readStoredColorThemeMode());
  const [ttsAutoplay, setTtsAutoplayState] = useState(() => readCachedTtsAutoplay());
  const [prefsLoaded, setPrefsLoaded] = useState(false);

  const fetchPrefs = useCallback(async () => {
    if (!token) {
      setShowTokenUsageInChatState(true);
      setHideShortThinkingState(true);
      setUsageCurrencyDisplayState(normalizeUsageCurrencyMode());
      setColorThemeModeState(readStoredColorThemeMode());
      setTtsAutoplayState(readCachedTtsAutoplay());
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
        if (typeof prefs.tts_autoplay === 'boolean') {
          setTtsAutoplayState(prefs.tts_autoplay);
          writeCachedTtsAutoplay(prefs.tts_autoplay);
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

  // Ctrl/Cmd+F1 快捷切换亮/暗（对齐 Desktop）。system 态按系统实际主题取反，不会切回 system。
  // F1 浏览器默认是打开帮助，preventDefault 掉；只认带 Ctrl/Cmd 的组合，不与输入框冲突。
  useEffect(() => {
    const onKey = (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === 'F1') {
        e.preventDefault();
        const next =
          colorThemeMode === COLOR_THEME_SYSTEM
            ? getSystemPrefersDark()
              ? COLOR_THEME_LIGHT
              : COLOR_THEME_DARK
            : colorThemeMode === COLOR_THEME_LIGHT
              ? COLOR_THEME_DARK
              : COLOR_THEME_LIGHT;
        setColorThemeMode(next);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [colorThemeMode, setColorThemeMode]);

  const setTtsAutoplay = useCallback(
    async (value) => {
      const next = !!value;
      setTtsAutoplayState(next);
      writeCachedTtsAutoplay(next); // 缓存兜底，但后端为准（下次 fetchPrefs 会覆盖）
      if (!token) return;
      try {
        await fetch(API_PREFS, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ tts_autoplay: next }),
        });
      } catch {
        /* ignore：本地已更新，下次进入会从后端对齐 */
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
      ttsAutoplay,
      setTtsAutoplay,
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
      ttsAutoplay,
      setTtsAutoplay,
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

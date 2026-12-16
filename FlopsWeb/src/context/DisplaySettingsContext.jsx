import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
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
import { setCurrentUserTimeZone } from '../utils/timeZoneState.js';
import {
  readLocalTtsEnabled,
  subscribeLocalTtsEnabled,
  writeLocalTtsEnabled,
} from '../utils/ttsDevicePreference.js';
import {
  DEFAULT_MID_GEN_SEND_MODE,
  normalizeMidGenerationSendMode,
  readLocalDirectSubagentComposerMode,
  writeLocalDirectSubagentComposerMode,
  subscribeLocalDirectSubagentComposerMode,
} from '../flops-chat-ui';

const DisplaySettingsContext = createContext(null);

const API_PREFS = '/api/user/layout-preferences';
const API_TIME_ZONE = '/api/user/timezone';
const DEFAULT_TIME_ZONE = 'Asia/Shanghai';

function validateTimeZone(value) {
  const raw = String(value || '').trim();
  if (!raw) return null;
  try {
    return new Intl.DateTimeFormat('en-US', { timeZone: raw }).resolvedOptions().timeZone || raw;
  } catch {
    return null;
  }
}

// TTS 朗读开关：本机独立偏好（不随账号跨端同步，默认关闭）。
// 历史账号级 layout-preferences.tts_autoplay 留给未升级旧客户端兼容，本端不再读写。

export function DisplaySettingsProvider({ children }) {
  const { token, getAuthHeaders } = useAuthContext();
  const [showTokenUsageInChat, setShowTokenUsageInChatState] = useState(true);
  const [hideShortThinking, setHideShortThinkingState] = useState(true);
  const [midGenerationSendMode, setMidGenerationSendModeState] = useState(DEFAULT_MID_GEN_SEND_MODE);
  const [usageCurrencyDisplay, setUsageCurrencyDisplayState] = useState(() => normalizeUsageCurrencyMode());
  const [colorThemeMode, setColorThemeModeState] = useState(() => readStoredColorThemeMode());
  const [ttsAutoplay, setTtsAutoplayState] = useState(() => readLocalTtsEnabled());
  const [directSubagentComposerMode, setDirectSubagentComposerModeState] = useState(
    () => readLocalDirectSubagentComposerMode(),
  );
  const identity = String(token || '');
  const [timeZoneRecord, setTimeZoneRecord] = useState({ identity: '', value: DEFAULT_TIME_ZONE });
  const [prefsLoaded, setPrefsLoaded] = useState(false);
  const prefsRequestRef = useRef(0);
  const identityRef = useRef(identity);
  identityRef.current = identity;
  const timeZone = timeZoneRecord.identity === identity ? timeZoneRecord.value : DEFAULT_TIME_ZONE;
  // Shared cores read through a getter. Setting this before rendering children
  // prevents one signed-in identity from seeing the prior identity's zone.
  setCurrentUserTimeZone(timeZone);

  const fetchPrefs = useCallback(async () => {
    const requestId = ++prefsRequestRef.current;
    const requestIdentity = String(token || '');
    if (!token) {
      setShowTokenUsageInChatState(true);
      setHideShortThinkingState(true);
      setMidGenerationSendModeState(DEFAULT_MID_GEN_SEND_MODE);
      setUsageCurrencyDisplayState(normalizeUsageCurrencyMode());
      setColorThemeModeState(readStoredColorThemeMode());
      setTtsAutoplayState(readLocalTtsEnabled());
      setDirectSubagentComposerModeState(readLocalDirectSubagentComposerMode());
      setTimeZoneRecord({ identity: '', value: DEFAULT_TIME_ZONE });
      setPrefsLoaded(true);
      return;
    }
    setPrefsLoaded(false);
    setTimeZoneRecord((previous) => (
      previous.identity === requestIdentity
        ? previous
        : { identity: requestIdentity, value: DEFAULT_TIME_ZONE }
    ));
    try {
      const headers = getAuthHeaders();
      const [prefsResponse, timeZoneResponse] = await Promise.all([
        fetch(API_PREFS, { headers }),
        fetch(API_TIME_ZONE, { headers }),
      ]);
      if (requestId !== prefsRequestRef.current || identityRef.current !== requestIdentity) return;
      if (prefsResponse.ok) {
        const prefs = await prefsResponse.json();
        if (typeof prefs === 'object' && prefs !== null) {
        if (typeof prefs.show_token_usage_in_chat === 'boolean') {
          setShowTokenUsageInChatState(prefs.show_token_usage_in_chat);
        }
        if (typeof prefs.hide_short_thinking === 'boolean') {
          setHideShortThinkingState(prefs.hide_short_thinking);
        }
        setMidGenerationSendModeState(normalizeMidGenerationSendMode(prefs.mid_generation_send_mode));
        if (prefs.usage_currency_display != null) {
          setUsageCurrencyDisplayState(normalizeUsageCurrencyMode(prefs.usage_currency_display));
        }
        if (prefs.color_theme != null) {
          const next = normalizeColorThemeMode(prefs.color_theme);
          setColorThemeModeState(next);
          writeStoredColorThemeMode(next);
        }
        }
      }
      if (timeZoneResponse.ok) {
        const data = await timeZoneResponse.json();
        const next = validateTimeZone(data?.time_zone ?? data?.timeZone);
        if (next && requestId === prefsRequestRef.current && identityRef.current === requestIdentity) {
          setTimeZoneRecord({ identity: requestIdentity, value: next });
        }
      }
    } catch {
      /* keep default */
    } finally {
      if (requestId === prefsRequestRef.current && identityRef.current === requestIdentity) {
        setPrefsLoaded(true);
      }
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

  const setMidGenerationSendMode = useCallback(
    async (value) => {
      const next = normalizeMidGenerationSendMode(value);
      setMidGenerationSendModeState(next);
      if (!token) return;
      try {
        await fetch(API_PREFS, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ mid_generation_send_mode: next }),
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

  useEffect(() => subscribeLocalTtsEnabled((enabled) => {
    setTtsAutoplayState(enabled);
  }), []);

  useEffect(() => subscribeLocalDirectSubagentComposerMode((mode) => {
    setDirectSubagentComposerModeState(mode);
  }), []);

  const setTtsAutoplay = useCallback((value) => {
    const next = writeLocalTtsEnabled(value);
    setTtsAutoplayState(next);
  }, []);

  const setDirectSubagentComposerMode = useCallback((value) => {
    const next = writeLocalDirectSubagentComposerMode(value);
    setDirectSubagentComposerModeState(next);
  }, []);

  const setTimeZone = useCallback(
    async (value) => {
      const next = validateTimeZone(value);
      if (!next) throw new Error('请输入有效的 IANA 时区，例如 Asia/Shanghai。');
      const previous = timeZone;
      const requestIdentity = identity;
      setTimeZoneRecord({ identity: requestIdentity, value: next });
      if (!token) return next;
      try {
        const response = await fetch(API_TIME_ZONE, {
          method: 'PUT',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ time_zone: next }),
        });
        if (!response.ok) {
          const detail = await response.text();
          throw new Error(detail || `HTTP ${response.status}`);
        }
        const saved = await response.json();
        const canonical = validateTimeZone(saved?.time_zone ?? saved?.timeZone);
        if (canonical && identityRef.current === requestIdentity) {
          setTimeZoneRecord({ identity: requestIdentity, value: canonical });
        }
        return canonical || next;
      } catch (error) {
        if (identityRef.current === requestIdentity) {
          setTimeZoneRecord({ identity: requestIdentity, value: previous });
        }
        throw error;
      }
    },
    [identity, timeZone, token, getAuthHeaders],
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
      midGenerationSendMode,
      setMidGenerationSendMode,
      usageCurrencyDisplay,
      setUsageCurrencyDisplay,
      colorThemeMode,
      setColorThemeMode,
      resolvedColorTheme,
      ttsAutoplay,
      setTtsAutoplay,
      directSubagentComposerMode,
      setDirectSubagentComposerMode,
      timeZone,
      setTimeZone,
      prefsLoaded,
      refreshPrefs: fetchPrefs,
    }),
    [
      showTokenUsageInChat,
      setShowTokenUsageInChat,
      hideShortThinking,
      setHideShortThinking,
      midGenerationSendMode,
      setMidGenerationSendMode,
      usageCurrencyDisplay,
      setUsageCurrencyDisplay,
      colorThemeMode,
      setColorThemeMode,
      resolvedColorTheme,
      ttsAutoplay,
      setTtsAutoplay,
      directSubagentComposerMode,
      setDirectSubagentComposerMode,
      timeZone,
      setTimeZone,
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

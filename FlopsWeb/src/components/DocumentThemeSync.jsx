import { useEffect, useLayoutEffect, useMemo, useRef } from 'react';
import { useLocation } from 'react-router-dom';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import {
  applyColorThemeToDocument,
  normalizeColorThemeMode,
  pathUsesFixedLightChrome,
  resolveEffectiveTheme,
} from '../utils/colorTheme.js';

/**
 * 将用户主题同步到 document.documentElement；少数固定浅色调试页例外，
 * 与 DisplaySettingsProvider 解耦（Provider 在 Router 外无法用 useLocation）。
 */
export default function DocumentThemeSync() {
  const location = useLocation();
  const { colorThemeMode } = useDisplaySettings();

  const backend = useMemo(
    () => pathUsesFixedLightChrome(location.pathname),
    [location.pathname],
  );

  const documentTheme = useMemo(() => {
    if (backend) return 'light';
    return resolveEffectiveTheme(colorThemeMode);
  }, [backend, colorThemeMode]);

  useLayoutEffect(() => {
    applyColorThemeToDocument(documentTheme);
  }, [documentTheme]);

  const pathRef = useRef(location.pathname);
  const modeRef = useRef(colorThemeMode);
  useLayoutEffect(() => {
    pathRef.current = location.pathname;
    modeRef.current = colorThemeMode;
  }, [location.pathname, colorThemeMode]);

  useEffect(() => {
    if (normalizeColorThemeMode(colorThemeMode) !== 'system') return;
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = () => {
      if (pathUsesFixedLightChrome(pathRef.current)) return;
      applyColorThemeToDocument(resolveEffectiveTheme(modeRef.current));
    };
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, [colorThemeMode]);

  return null;
}

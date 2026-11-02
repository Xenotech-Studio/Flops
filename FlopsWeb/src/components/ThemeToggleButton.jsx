import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import './ThemeToggleButton.css';

const NEXT_MODE = { system: 'light', light: 'dark', dark: 'system' };
const LABELS = { system: '自动（跟随系统）', light: '亮色', dark: '暗色' };

export default function ThemeToggleButton({ lang = 'zh' }) {
  const { colorThemeMode, setColorThemeMode } = useDisplaySettings();
  const label = lang === 'en' ? `Theme: ${{ system: 'System', light: 'Light', dark: 'Dark' }[colorThemeMode]}` : `主题：${LABELS[colorThemeMode]}`;
  return (
    <button type="button" className="theme-toggle-btn" title={label} aria-label={label}
      onClick={() => setColorThemeMode(NEXT_MODE[colorThemeMode])}>
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        {colorThemeMode === 'light' ? <>
          <circle cx="12" cy="12" r="4" />
          <path d="M12 2v2m0 16v2M2 12h2m16 0h2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42" />
        </> : colorThemeMode === 'dark' ? (
          <path d="M21 12.8A9 9 0 0 1 11.2 3 9 9 0 1 0 21 12.8Z" />
        ) : <>
          <circle cx="12" cy="12" r="8" />
          <path d="M15 4.58A8 8 0 0 1 9 19.42Z" fill="currentColor" stroke="none" />
          <path d="m16 2-8 20" />
        </>}
      </svg>
    </button>
  );
}

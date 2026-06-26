import { useEffect, useMemo } from 'react';
import { useLocation } from 'react-router-dom';
import Settings from '../pages/Settings.jsx';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import { parseSettingsRouteSection } from '../constants/settingsNavigation.js';
import './SettingsModalOverlay.css';

/** 在主界面（Chat 不卸载）上以遮罩展示设置；路由仍为 /settings* */
export default function SettingsModalOverlay({ onClose }) {
  const location = useLocation();
  const sectionId = useMemo(() => parseSettingsRouteSection(location.pathname), [location.pathname]);
  const { refreshPrefs } = useDisplaySettings();

  // 每次打开设置弹窗时重新从服务端拉取偏好（以便跨端同步生效）
  useEffect(() => {
    if (refreshPrefs) refreshPrefs();
  }, [refreshPrefs]);

  useEffect(() => {
    const onKey = (e) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose]);

  return (
    <div
      className={`settings-modal-root settings-modal-root--section-${sectionId}`}
      role="presentation"
      data-settings-section={sectionId}
    >
      <div className="settings-modal-backdrop" onClick={onClose} aria-hidden />
      <div
        className="settings-modal-panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="settings-modal-title"
      >
        <Settings onClose={onClose} />
      </div>
    </div>
  );
}

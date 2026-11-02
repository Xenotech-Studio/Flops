import { useLocation, useNavigate } from 'react-router-dom';
import { LANGUAGE_STORAGE_KEY, languagePath } from '../utils/publicLanguage.js';

export default function useLang() {
  const location = useLocation();
  const navigate = useNavigate();
  const lang = /^\/cn(?:\/|$)/.test(location.pathname) ? 'zh' : 'en';
  const path = (href) => languagePath(href, lang);
  const setLang = (next) => {
    if (next !== 'en' && next !== 'zh') return;
    try { localStorage.setItem(LANGUAGE_STORAGE_KEY, next); } catch { /* Navigation still works without storage. */ }
    navigate(languagePath(location.pathname, next) + location.search + location.hash);
  };
  return { lang, en: lang === 'en', path, setLang };
}

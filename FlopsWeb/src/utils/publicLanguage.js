export const LANGUAGE_STORAGE_KEY = 'flops_public_language';

export function languagePath(path, lang) {
  const bare = path.replace(/^\/(?:cn|en)(?=\/|$)/, '') || '/';
  return lang === 'zh' ? `/cn${bare === '/' ? '' : bare}` : bare;
}

export function preferredLanguage() {
  try {
    const saved = localStorage.getItem(LANGUAGE_STORAGE_KEY);
    if (saved === 'en' || saved === 'zh') return saved;
  } catch { /* Storage can be unavailable in private browsing. */ }
  return /^zh/i.test(navigator.language || '') ? 'zh' : 'en';
}

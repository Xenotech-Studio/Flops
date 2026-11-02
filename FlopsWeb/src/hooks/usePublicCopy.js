import { useCallback } from 'react';
import useLang from './useLang.js';

export default function usePublicCopy(dictionary) {
  const language = useLang();
  const t = useCallback((text) => language.en ? dictionary[text] ?? text : text, [language.en, dictionary]);
  return { ...language, t };
}

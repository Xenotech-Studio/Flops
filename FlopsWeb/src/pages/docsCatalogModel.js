import { languagePath } from '../utils/publicLanguage.js';

export const DOC_GROUP_LABELS_EN = {
  '参考': 'Reference',
  '概览': 'Overview',
  '架构说明': 'Architecture',
  '资源节点': 'Resource Nodes',
  '产品动态': 'Product Updates',
};

export const DOC_SECTION_LABELS_EN = {
  use: 'User Guide',
  build: 'Developers',
  contribute: 'Contribute',
  changelog: "What's New",
};

/**
 * Build localized docs pages & groups using O(P + G) first-match Map indexes,
 * replacing repeated O(P_zh * P_en), O(G_zh * G_en * P_g^2), and O(P^2) scans.
 */
export function buildLocalizedDocsCatalog({
  docPages,
  enPages,
  docGroups,
  enGroups,
  lang,
  groupLabels = DOC_GROUP_LABELS_EN,
}) {
  const en = lang === 'en';

  let enPagesBySlug = null;
  if (en && Array.isArray(enPages) && enPages.length > 0) {
    enPagesBySlug = new Map();
    for (let i = 0; i < enPages.length; i += 1) {
      const candidate = enPages[i];
      if (!enPagesBySlug.has(candidate.slug)) {
        enPagesBySlug.set(candidate.slug, candidate);
      }
    }
  }

  const allPagesBySlug = new Map();
  const allPages = new Array(docPages.length);
  for (let i = 0; i < docPages.length; i += 1) {
    const page = docPages[i];
    const translated = enPagesBySlug ? enPagesBySlug.get(page.slug) : undefined;
    const localized = {
      ...(translated || page),
      href: languagePath(page.href, lang),
      untranslated: en && !translated,
    };
    allPages[i] = localized;
    if (!allPagesBySlug.has(localized.slug)) {
      allPagesBySlug.set(localized.slug, localized);
    }
  }

  let enGroupIndexBySlug = null;
  if (en && Array.isArray(enGroups) && enGroups.length > 0) {
    enGroupIndexBySlug = new Map();
    for (let gi = 0; gi < enGroups.length; gi += 1) {
      const candidatePages = enGroups[gi].pages;
      for (let pi = 0; pi < candidatePages.length; pi += 1) {
        const slug = candidatePages[pi].slug;
        if (!enGroupIndexBySlug.has(slug)) {
          enGroupIndexBySlug.set(slug, gi);
        }
      }
    }
  }

  const allGroups = new Array(docGroups.length);
  for (let gi = 0; gi < docGroups.length; gi += 1) {
    const group = docGroups[gi];
    let title = group.title;
    if (en) {
      let bestEnIdx = Infinity;
      if (enGroupIndexBySlug) {
        for (let pi = 0; pi < group.pages.length; pi += 1) {
          const idx = enGroupIndexBySlug.get(group.pages[pi].slug);
          if (idx !== undefined && idx < bestEnIdx) {
            bestEnIdx = idx;
          }
        }
      }
      const matchedTitle = bestEnIdx < Infinity ? enGroups[bestEnIdx]?.title : undefined;
      title = matchedTitle || groupLabels[group.title] || group.title;
    }
    const pages = new Array(group.pages.length);
    for (let pi = 0; pi < group.pages.length; pi += 1) {
      pages[pi] = allPagesBySlug.get(group.pages[pi].slug);
    }
    allGroups[gi] = { ...group, title, pages };
  }

  return { allPages, allGroups };
}

/**
 * Merge Chinese and English search index entries in O(I_zh + I_en) using a first-match Map.
 */
export function mergeLocalizedDocIndex(
  chinese,
  english,
  lang,
  sectionLabels = DOC_SECTION_LABELS_EN,
) {
  const en = lang === 'en';
  let enBySlug = null;
  if (en && Array.isArray(english) && english.length > 0) {
    enBySlug = new Map();
    for (let i = 0; i < english.length; i += 1) {
      const candidate = english[i];
      if (!enBySlug.has(candidate.slug)) {
        enBySlug.set(candidate.slug, candidate);
      }
    }
  }
  const merged = new Array(chinese.length);
  for (let i = 0; i < chinese.length; i += 1) {
    const page = chinese[i];
    const translated = enBySlug ? enBySlug.get(page.slug) : undefined;
    merged[i] = {
      ...(translated || page),
      canonical_url: languagePath(page.canonical_url, lang),
      section_url: languagePath(page.section_url, lang),
      section_title: en ? sectionLabels[page.section] || page.section_title : page.section_title,
    };
  }
  return merged;
}

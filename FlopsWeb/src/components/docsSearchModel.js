const preparedIndexCache = new WeakMap();

export function normalizeSearchText(text) {
  return text.normalize('NFKC').toLowerCase().replace(/\s+/g, '');
}

export function matchScoreNormalized(value, query) {
  const exact = value.indexOf(query);
  if (exact >= 0) return 100 - Math.min(exact, 50);
  let cursor = 0;
  let first = -1;
  for (const character of query) {
    const index = value.indexOf(character, cursor);
    if (index < 0) return 0;
    if (first < 0) first = index;
    cursor = index + character.length;
  }
  return Math.max(1, 40 - (cursor - first) - Math.min(first, 20));
}

export function prepareDocsSearchIndex(pages) {
  const prepared = new Array(pages.length);
  for (let i = 0; i < pages.length; i += 1) {
    const page = pages[i];
    const rawHeadings = page.headings;
    const headings = new Array(rawHeadings.length);
    for (let hi = 0; hi < rawHeadings.length; hi += 1) {
      headings[hi] = normalizeSearchText(rawHeadings[hi].text);
    }
    prepared[i] = {
      page,
      title: normalizeSearchText(page.title),
      summary: normalizeSearchText(page.summary),
      headings,
    };
  }
  return prepared;
}

function getCachedPreparedIndex(pages) {
  let prepared = preparedIndexCache.get(pages);
  if (!prepared) {
    prepared = prepareDocsSearchIndex(pages);
    preparedIndexCache.set(pages, prepared);
  }
  return prepared;
}

/**
 * Search docs pages with lazy per-`pages`-reference Unicode normalization cache.
 * - Empty/whitespace queries avoid normalizing or sorting (`O(P)` section-first slice).
 * - Non-empty queries normalize each page/heading once per `pages` array reference
 *   (automatically invalidated on language switch and GC'd via WeakMap).
 */
export function searchDocs(pages, query, section, limit = 8) {
  if (!Array.isArray(pages) || pages.length === 0 || limit <= 0) return [];
  const tokens = query.normalize('NFKC').toLowerCase().trim().split(/\s+/).filter(Boolean);

  if (tokens.length === 0) {
    const inSection = [];
    const others = [];
    for (let i = 0; i < pages.length; i += 1) {
      const page = pages[i];
      if (page.section === section) {
        if (inSection.length < limit) inSection.push({ page, score: 12 });
      } else if (others.length < limit) {
        others.push({ page, score: 0 });
      }
      if (inSection.length === limit) break;
    }
    const need = limit - inSection.length;
    if (need > 0 && others.length > 0) {
      for (let i = 0; i < need && i < others.length; i += 1) {
        inSection.push(others[i]);
      }
    }
    return inSection;
  }

  const prepared = getCachedPreparedIndex(pages);
  const matches = [];
  for (let i = 0; i < prepared.length; i += 1) {
    const entry = prepared[i];
    let total = 0;
    let matched = true;
    for (let ti = 0; ti < tokens.length; ti += 1) {
      const token = tokens[ti];
      let best = matchScoreNormalized(entry.title, token) * 3;
      const summaryScore = matchScoreNormalized(entry.summary, token) * 0.5;
      if (summaryScore > best) best = summaryScore;
      const headings = entry.headings;
      for (let hi = 0; hi < headings.length; hi += 1) {
        const hs = matchScoreNormalized(headings[hi], token) * 0.9;
        if (hs > best) best = hs;
      }
      if (!best) {
        matched = false;
        break;
      }
      total += best;
    }
    if (matched) {
      matches.push({
        page: entry.page,
        score: total + (entry.page.section === section ? 12 : 0),
      });
    }
  }

  matches.sort((a, b) => b.score - a.score);
  return matches.length > limit ? matches.slice(0, limit) : matches;
}

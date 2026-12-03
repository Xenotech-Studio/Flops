/**
 * Precompute updated_at epochs once per item (O(N) parses instead of O(N log N)
 * comparator parses) while preserving exact descending order, stability on ties,
 * non-mutation, and missing/invalid timestamp semantics.
 */
export function sortByUpdatedAtDesc(items, getEpoch) {
  if (!Array.isArray(items) || items.length === 0) return [];
  if (items.length === 1) return [items[0]];

  const keyed = new Array(items.length);
  for (let i = 0; i < items.length; i += 1) {
    const item = items[i];
    keyed[i] = { item, epoch: getEpoch(item?.updated_at) };
  }
  keyed.sort((a, b) => b.epoch - a.epoch);

  const out = new Array(items.length);
  for (let i = 0; i < items.length; i += 1) {
    out[i] = keyed[i].item;
  }
  return out;
}

/**
 * Filter archived conversations and sort by updated_at descending with O(A)
 * epoch parses (zero parses when fewer than 2 archived items match).
 */
export function filterAndSortArchivedByUpdatedAtDesc(conversations, archivedIds, getEpoch) {
  if (!Array.isArray(conversations) || conversations.length === 0 || !archivedIds) return [];

  const matched = [];
  for (let i = 0; i < conversations.length; i += 1) {
    const c = conversations[i];
    if (archivedIds.has(String(c.id))) matched.push(c);
  }
  if (matched.length <= 1) return matched;

  const keyed = new Array(matched.length);
  for (let i = 0; i < matched.length; i += 1) {
    const item = matched[i];
    keyed[i] = { item, epoch: getEpoch(item?.updated_at) };
  }
  keyed.sort((a, b) => b.epoch - a.epoch);

  for (let i = 0; i < matched.length; i += 1) {
    matched[i] = keyed[i].item;
  }
  return matched;
}

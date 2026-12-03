const zhProjectNameCollator = new Intl.Collator('zh-Hans-CN');

export function compareCoplannerProjectByName(a, b) {
  return zhProjectNameCollator.compare(String(a?.name || ''), String(b?.name || ''));
}

/**
 * Partition Coplanner projects into active and archived lists, each sorted
 * stably by localized zh-Hans-CN name using a shared Intl.Collator instance.
 */
export function partitionAndSortCoplannerProjects(projects) {
  const activeProjects = [];
  const archivedProjects = [];
  if (Array.isArray(projects)) {
    for (let i = 0; i < projects.length; i += 1) {
      const p = projects[i];
      if (p?.archived) archivedProjects.push(p);
      else activeProjects.push(p);
    }
  }
  activeProjects.sort(compareCoplannerProjectByName);
  archivedProjects.sort(compareCoplannerProjectByName);
  return { activeProjects, archivedProjects };
}

/**
 * Return a new array of Coplanner projects sorted with archived items last
 * and ties broken stably by localized zh-Hans-CN name.
 */
export function sortCoplannerProjectsArchivedLast(projects) {
  if (!Array.isArray(projects) || projects.length === 0) return [];
  return [...projects].sort((a, b) => {
    const aa = a?.archived ? 1 : 0;
    const ab = b?.archived ? 1 : 0;
    if (aa !== ab) return aa - ab;
    return compareCoplannerProjectByName(a, b);
  });
}

/**
 * 异构侧栏行模型：
 *   { type: 'section-header', key, text }
 *   { type: 'project-row', key, project, expanded, count, canExpandTree }
 *   { type: 'folder-row', key, folder, projectId, expanded, count, canExpandTree, isLastFolder }
 *   { type: 'project-archived-toggle', key, projectId, expanded, count }
 *   { type: 'conversation', key, conv, archived, projectId?, folderId?, depth? }
 *   { type: 'global-archived-toggle', key, expanded, count }
 *   { type: 'empty-hint', key, text }
 *
 * Single-pass bucketing over `conversations`:
 * - Computes `archivedIds.has(String(c.id))` once per conversation (instead of 2x per project conv).
 * - Collapsed projects only increment counts (zero intermediate arrays).
 * - Expanded projects bucket directly into `byFolder` / `unfoldered` / `archived` with zero
 *   intermediate `projConvs` / `projUnarchived` / `.slice()` allocations.
 */
export function buildSidebarRows({
  projects,
  conversations,
  archivedIds,
  expandedProjectIds,
  projectArchivedExpandedIds,
  globalArchivedExpanded,
  foldersByProject,
  expandedFolderIds,
}) {
  const rows = [];
  const byProject = new Map();
  const recentActive = [];
  const recentArchived = globalArchivedExpanded ? [] : null;
  let recentArchivedCount = 0;

  for (let i = 0; i < conversations.length; i += 1) {
    const c = conversations[i];
    const rawPid = c?.flowtask_project_id;
    const pid = typeof rawPid === 'string' ? rawPid.trim() : '';
    const isArchived = archivedIds.has(String(c.id));

    if (pid) {
      let bucket = byProject.get(pid);
      if (!bucket) {
        const expanded = expandedProjectIds.has(pid);
        bucket = {
          expanded,
          archivedExpanded: expanded && projectArchivedExpandedIds.has(pid),
          unarchivedCount: 0,
          archivedCount: 0,
          byFolder: null,
          unfoldered: null,
          archived: null,
        };
        byProject.set(pid, bucket);
      }

      if (isArchived) {
        bucket.archivedCount += 1;
        if (bucket.archivedExpanded) {
          if (!bucket.archived) bucket.archived = [];
          bucket.archived.push(c);
        }
      } else {
        bucket.unarchivedCount += 1;
        if (bucket.expanded) {
          const rawFid = c?.flowtask_folder_id;
          const fid = typeof rawFid === 'string' ? rawFid.trim() : '';
          if (fid) {
            if (!bucket.byFolder) bucket.byFolder = new Map();
            let flist = bucket.byFolder.get(fid);
            if (!flist) {
              flist = [];
              bucket.byFolder.set(fid, flist);
            }
            flist.push(c);
          } else {
            if (!bucket.unfoldered) bucket.unfoldered = [];
            bucket.unfoldered.push(c);
          }
        }
      }
    } else if (isArchived) {
      recentArchivedCount += 1;
      if (recentArchived) recentArchived.push(c);
    } else {
      recentActive.push(c);
    }
  }

  rows.push({ type: 'section-header', key: 'sh-projects', text: '项目' });

  if (projects.length === 0) {
    rows.push({ type: 'empty-hint', key: 'eh-projects', text: '还没有项目' });
  }
  for (let pi = 0; pi < projects.length; pi += 1) {
    const p = projects[pi];
    const pid = String(p.id);
    const expanded = expandedProjectIds.has(pid);
    const bucket = byProject.get(pid);
    const unarchivedCount = bucket ? bucket.unarchivedCount : 0;
    const archivedCount = bucket ? bucket.archivedCount : 0;

    const folderList = Array.isArray(foldersByProject?.[pid]) ? foldersByProject[pid] : [];
    rows.push({
      type: 'project-row',
      key: `proj-${pid}`,
      project: p,
      expanded,
      count: unarchivedCount,
      canExpandTree: folderList.length > 0 || unarchivedCount > 0 || archivedCount > 0,
    });

    if (expanded) {
      const byFolder = bucket ? bucket.byFolder : null;
      const lastFolderIdx = folderList.length - 1;
      for (let fi = 0; fi < folderList.length; fi += 1) {
        const f = folderList[fi];
        const fid = String(f.id);
        const fExpanded = expandedFolderIds.has(fid);
        const folderConvs = byFolder ? byFolder.get(fid) : undefined;
        const fCount = folderConvs ? folderConvs.length : 0;
        rows.push({
          type: 'folder-row',
          key: `folder-${fid}`,
          folder: f,
          projectId: pid,
          expanded: fExpanded,
          count: fCount,
          canExpandTree: fCount > 0,
          isLastFolder: fi === lastFolderIdx,
        });
        if (fExpanded && folderConvs) {
          for (let ci = 0; ci < fCount; ci += 1) {
            const c = folderConvs[ci];
            rows.push({
              type: 'conversation',
              key: `fconv-${c.id}`,
              conv: c,
              archived: false,
              projectId: pid,
              folderId: fid,
              depth: 2,
            });
          }
        }
      }

      const unfoldered = bucket ? bucket.unfoldered : null;
      if (unfoldered) {
        for (let ci = 0; ci < unfoldered.length; ci += 1) {
          const c = unfoldered[ci];
          rows.push({
            type: 'conversation',
            key: `pconv-${c.id}`,
            conv: c,
            archived: false,
            projectId: pid,
            depth: 1,
          });
        }
      }

      if (archivedCount > 0) {
        const aExpanded = projectArchivedExpandedIds.has(pid);
        rows.push({
          type: 'project-archived-toggle',
          key: `pat-${pid}`,
          projectId: pid,
          expanded: aExpanded,
          count: archivedCount,
        });
        const archived = bucket ? bucket.archived : null;
        if (aExpanded && archived) {
          for (let ci = 0; ci < archived.length; ci += 1) {
            const c = archived[ci];
            rows.push({
              type: 'conversation',
              key: `pconva-${c.id}`,
              conv: c,
              archived: true,
              projectId: pid,
              depth: 1,
            });
          }
        }
      }
    }
  }

  rows.push({ type: 'section-header', key: 'sh-recent', text: '近期对话' });
  if (recentActive.length === 0) {
    rows.push({ type: 'empty-hint', key: 'eh-recent', text: '暂无未归项目的对话' });
  } else {
    for (let i = 0; i < recentActive.length; i += 1) {
      const c = recentActive[i];
      rows.push({ type: 'conversation', key: `rconv-${c.id}`, conv: c, archived: false });
    }
  }

  if (recentArchivedCount > 0) {
    rows.push({
      type: 'global-archived-toggle',
      key: 'gat',
      expanded: globalArchivedExpanded,
      count: recentArchivedCount,
    });
    if (globalArchivedExpanded && recentArchived) {
      for (let i = 0; i < recentArchived.length; i += 1) {
        const c = recentArchived[i];
        rows.push({ type: 'conversation', key: `rconva-${c.id}`, conv: c, archived: true });
      }
    }
  }

  return rows;
}

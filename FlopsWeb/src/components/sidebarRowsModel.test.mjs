import test from 'node:test';
import assert from 'node:assert/strict';

import { buildSidebarRows } from './sidebarRowsModel.js';

function legacyBuildSidebarRows({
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
  const recentArchived = [];

  for (const c of conversations) {
    const pid = typeof c?.flowtask_project_id === 'string' && c.flowtask_project_id.trim()
      ? c.flowtask_project_id.trim()
      : null;
    if (pid) {
      if (!byProject.has(pid)) byProject.set(pid, []);
      byProject.get(pid).push(c);
    } else if (archivedIds.has(String(c.id))) {
      recentArchived.push(c);
    } else {
      recentActive.push(c);
    }
  }

  rows.push({ type: 'section-header', key: 'sh-projects', text: '项目' });
  if (projects.length === 0) {
    rows.push({ type: 'empty-hint', key: 'eh-projects', text: '还没有项目' });
  }
  for (const p of projects) {
    const pid = String(p.id);
    const expanded = expandedProjectIds.has(pid);
    const projConvs = byProject.get(pid) || [];
    const projUnarchived = projConvs.filter((c) => !archivedIds.has(String(c.id)));
    const projArchived = projConvs.filter((c) => archivedIds.has(String(c.id)));

    const folderList = Array.isArray(foldersByProject?.[pid]) ? foldersByProject[pid] : [];
    rows.push({
      type: 'project-row',
      key: `proj-${pid}`,
      project: p,
      expanded,
      count: projUnarchived.length,
      canExpandTree:
        folderList.length > 0 || projUnarchived.length > 0 || projArchived.length > 0,
    });

    if (expanded) {
      const folders = folderList;
      const convsByFolder = new Map();
      const projUnfolderedUnarchived = [];
      for (const c of projUnarchived) {
        const fid = typeof c?.flowtask_folder_id === 'string' && c.flowtask_folder_id.trim()
          ? c.flowtask_folder_id.trim()
          : null;
        if (fid) {
          if (!convsByFolder.has(fid)) convsByFolder.set(fid, []);
          convsByFolder.get(fid).push(c);
        } else {
          projUnfolderedUnarchived.push(c);
        }
      }

      for (let fi = 0; fi < folders.length; fi += 1) {
        const f = folders[fi];
        const fid = String(f.id);
        const fExpanded = expandedFolderIds.has(fid);
        const folderConvs = (convsByFolder.get(fid) || []).slice();
        rows.push({
          type: 'folder-row',
          key: `folder-${fid}`,
          folder: f,
          projectId: pid,
          expanded: fExpanded,
          count: folderConvs.length,
          canExpandTree: folderConvs.length > 0,
          isLastFolder: fi === folders.length - 1,
        });
        if (fExpanded) {
          for (const c of folderConvs) {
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

      for (const c of projUnfolderedUnarchived) {
        rows.push({
          type: 'conversation',
          key: `pconv-${c.id}`,
          conv: c,
          archived: false,
          projectId: pid,
          depth: 1,
        });
      }

      if (projArchived.length > 0) {
        const aExpanded = projectArchivedExpandedIds.has(pid);
        rows.push({
          type: 'project-archived-toggle',
          key: `pat-${pid}`,
          projectId: pid,
          expanded: aExpanded,
          count: projArchived.length,
        });
        if (aExpanded) {
          for (const c of projArchived) {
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
    for (const c of recentActive) {
      rows.push({ type: 'conversation', key: `rconv-${c.id}`, conv: c, archived: false });
    }
  }

  if (recentArchived.length > 0) {
    rows.push({
      type: 'global-archived-toggle',
      key: 'gat',
      expanded: globalArchivedExpanded,
      count: recentArchived.length,
    });
    if (globalArchivedExpanded) {
      for (const c of recentArchived) {
        rows.push({ type: 'conversation', key: `rconva-${c.id}`, conv: c, archived: true });
      }
    }
  }

  return rows;
}

function makeRng(seed) {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(1664525, state) + 1013904223) >>> 0;
    return state / 0x100000000;
  };
}

test('empty state, whitespace/non-string ids, orphan folders/projects, and archive isolation parity', () => {
  const emptyArgs = {
    projects: [],
    conversations: [],
    archivedIds: new Set(),
    expandedProjectIds: new Set(),
    projectArchivedExpandedIds: new Set(),
    globalArchivedExpanded: false,
    foldersByProject: {},
    expandedFolderIds: new Set(),
  };
  assert.deepEqual(buildSidebarRows(emptyArgs), legacyBuildSidebarRows(emptyArgs));

  const edgeArgs = {
    projects: [
      { id: 101, name: 'NumProj' },
      { id: 'p-only-archived', name: 'OnlyArchived' },
      { id: 'p-only-empty-folder', name: 'OnlyFolder' },
      { id: 'p-empty', name: 'Empty' },
    ],
    conversations: [
      { id: 1, flowtask_project_id: ' 101 ', flowtask_folder_id: ' f1 ' },
      { id: '2', flowtask_project_id: '101', flowtask_folder_id: '   ' },
      { id: '3', flowtask_project_id: '101', flowtask_folder_id: 'orphan-folder' },
      { id: '4', flowtask_project_id: '101', flowtask_folder_id: 'f1' }, // archived in proj -> must NOT appear in global archived or folder
      { id: '5', flowtask_project_id: 'p-only-archived' }, // archived -> project still canExpandTree
      { id: '6', flowtask_project_id: 'deleted-project' }, // orphan project
      { id: '7', flowtask_project_id: '   ' }, // blank -> recentActive
      { id: '8', flowtask_project_id: 999 }, // non-string -> recentActive
      { id: '9', flowtask_project_id: null }, // recentArchived
    ],
    archivedIds: new Set(['4', '5', '9']),
    expandedProjectIds: new Set(['101', 'p-only-archived', 'p-only-empty-folder']),
    projectArchivedExpandedIds: new Set(['101']),
    globalArchivedExpanded: true,
    foldersByProject: {
      '101': [{ id: 'f1', name: 'F1' }, { id: 'f2', name: 'F2-empty' }],
      'p-only-empty-folder': [{ id: 'f3', name: 'F3' }],
    },
    expandedFolderIds: new Set(['f1', 'f2']),
  };

  const actual = buildSidebarRows(edgeArgs);
  const expected = legacyBuildSidebarRows(edgeArgs);
  assert.deepEqual(actual, expected);

  // Verify archive isolation and counts explicitly
  const p101 = actual.find((r) => r.key === 'proj-101');
  assert.equal(p101.count, 3); // ids 1, 2, 3 (incl. orphan-folder unarchived, excl. archived id 4)
  const gat = actual.find((r) => r.key === 'gat');
  assert.equal(gat.count, 1); // only id 9 (ids 4 & 5 stay inside projects)
});

test('seeded differential fuzz parity across 100 random sidebar states', () => {
  for (let seed = 1; seed <= 100; seed += 1) {
    const rand = makeRng(seed * 1103515245);
    const nProj = Math.floor(rand() * 12);
    const projects = Array.from({ length: nProj }, (_, i) => ({
      id: rand() < 0.2 ? i : `p-${i}`,
      name: `P-${i}`,
    }));
    const foldersByProject = {};
    const expandedProjectIds = new Set();
    const projectArchivedExpandedIds = new Set();
    const expandedFolderIds = new Set();

    for (const p of projects) {
      const pid = String(p.id);
      if (rand() < 0.5) expandedProjectIds.add(pid);
      if (rand() < 0.5) projectArchivedExpandedIds.add(pid);
      const nf = Math.floor(rand() * 5);
      foldersByProject[pid] = Array.from({ length: nf }, (_, fi) => {
        const fid = `f-${pid}-${fi}`;
        if (rand() < 0.5) expandedFolderIds.add(fid);
        return { id: fid, name: `F-${fi}` };
      });
    }

    const nConv = Math.floor(rand() * 120);
    const archivedIds = new Set();
    const conversations = Array.from({ length: nConv }, (_, i) => {
      const id = rand() < 0.2 ? i : `c-${i}`;
      if (rand() < 0.3) archivedIds.add(String(id));
      let pid = null;
      let fid = null;
      if (nProj > 0 && rand() < 0.7) {
        if (rand() < 0.1) {
          pid = 'orphan-proj';
        } else {
          const p = projects[Math.floor(rand() * nProj)];
          pid = rand() < 0.15 ? ` ${p.id} ` : String(p.id);
          const fl = foldersByProject[String(p.id)] || [];
          if (fl.length > 0 && rand() < 0.6) {
            fid = rand() < 0.1 ? 'orphan-f' : fl[Math.floor(rand() * fl.length)].id;
          }
        }
      } else if (rand() < 0.1) {
        pid = '   ';
      }
      return { id, flowtask_project_id: pid, flowtask_folder_id: fid };
    });

    for (const globalArchivedExpanded of [false, true]) {
      const args = {
        projects,
        conversations,
        archivedIds,
        expandedProjectIds,
        projectArchivedExpandedIds,
        globalArchivedExpanded,
        foldersByProject,
        expandedFolderIds,
      };
      assert.deepEqual(buildSidebarRows(args), legacyBuildSidebarRows(args));
    }
  }
});

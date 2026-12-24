/**
 * 左侧栏 SWR 缓存：把 GET /conversations / /flowtask/projects / /flowtask/.../folders 三份
 * 列表按当前用户落 localStorage，下次打开时直接 seed 给 ConversationList 渲染，
 * 后台 fetch 回来再对账（按内容指纹决定是否真 setState）。
 *
 * 会话 title 以服务端加密形态（title_ciphertext + k_conv_blob）原样存盘，读出后再走
 * decryptConvListTitles 解密；与服务端 zero-plaintext 约定一致，不在 localStorage 里多写一份明文。
 *
 * 键 per-userId：未登录 / 切账号时各自一份；不主动清理（容量按版本号 key 直接淘汰旧版本）。
 */

const VERSION = "v1";
const PERSIST_KEY = `flops-sidebar-snapshot-${VERSION}`;
const MAX_PER_USER_BYTES = 1.5 * 1024 * 1024; // 1.5MB 软上限：超出就丢

function readAll() {
  if (typeof localStorage === "undefined") return {};
  try {
    const raw = localStorage.getItem(PERSIST_KEY);
    if (!raw) return {};
    const p = JSON.parse(raw);
    return p && typeof p === "object" && !Array.isArray(p) ? p : {};
  } catch {
    return {};
  }
}

function writeAll(map) {
  if (typeof localStorage === "undefined") return;
  try {
    const s = JSON.stringify(map);
    if (s.length > MAX_PER_USER_BYTES * 4) {
      /* 多用户聚合超大：保留最新一个 user 段 */
      const keys = Object.keys(map);
      keys.sort(
        (a, b) => (Number(map[b]?._t) || 0) - (Number(map[a]?._t) || 0),
      );
      const slim = {};
      if (keys[0]) slim[keys[0]] = map[keys[0]];
      localStorage.setItem(PERSIST_KEY, JSON.stringify(slim));
      return;
    }
    localStorage.setItem(PERSIST_KEY, s);
  } catch {
    /* quota / private mode */
  }
}

function normalizeUserId(userId) {
  const s = typeof userId === "string" ? userId.trim() : "";
  return s || "__anon__";
}

/**
 * @returns {{ conversations: any[] | null, projects: any[] | null, foldersByProject: Record<string, any[]> | null } | null}
 */
export function readSidebarSnapshot(userId) {
  const uid = normalizeUserId(userId);
  const map = readAll();
  const slot = map[uid];
  if (!slot || typeof slot !== "object") return null;
  return {
    conversations: Array.isArray(slot.conversations) ? slot.conversations : null,
    projects: Array.isArray(slot.projects) ? slot.projects : null,
    foldersByProject:
      slot.foldersByProject && typeof slot.foldersByProject === "object" && !Array.isArray(slot.foldersByProject)
        ? slot.foldersByProject
        : null,
  };
}

function writeSlot(userId, patch) {
  const uid = normalizeUserId(userId);
  const map = readAll();
  const prev = map[uid] && typeof map[uid] === "object" ? map[uid] : {};
  map[uid] = { ...prev, ...patch, _t: Date.now() };
  writeAll(map);
}

export function writeSidebarConversations(userId, list) {
  if (!Array.isArray(list)) return;
  writeSlot(userId, { conversations: list });
}

export function writeSidebarProjects(userId, list) {
  if (!Array.isArray(list)) return;
  writeSlot(userId, { projects: list });
}

export function writeSidebarFoldersByProject(userId, foldersByProject) {
  if (!foldersByProject || typeof foldersByProject !== "object") return;
  writeSlot(userId, { foldersByProject });
}

/**
 * 服务端 GET /conversations 列表内容指纹：用于 SWR 回填时决定 React 是否真 setState。
 * 涵盖：顺序、id、updated_at、title 密文 / 明文 sentinel、归属 project/folder、未读 / 进行中。
 */
export function conversationListFingerprint(list) {
  if (!Array.isArray(list)) return "";
  let s = "";
  for (const c of list) {
    if (!c) continue;
    s +=
      String(c.id ?? "") +
      "|" +
      String(c.updated_at ?? "") +
      "|" +
      String(c.title_ciphertext ?? c.title ?? "") +
      "|" +
      String(c.flowtask_project_id ?? "") +
      "|" +
      String(c.flowtask_folder_id ?? "") +
      "|" +
      (c.chat_v2_running ? "1" : "0") +
      "|" +
      (c.chat_v2_unread ? "1" : "0") +
      "|" +
      (c.deleting || c.deletion_state === "deleting" ? "1" : "0") +
      "|" +
      String(c.deletion_state ?? "") +
      "|" +
      String(c.deletion_error ?? "") +
      "\n";
  }
  return s;
}

export function projectListFingerprint(list) {
  if (!Array.isArray(list)) return "";
  let s = "";
  for (const p of list) {
    if (!p) continue;
    s +=
      String(p.id ?? "") +
      "|" +
      String(p.name ?? "") +
      "|" +
      String(p.description ?? "") +
      "|" +
      String(p.conversation_count ?? "") +
      "\n";
  }
  return s;
}

export function foldersByProjectFingerprint(map) {
  if (!map || typeof map !== "object") return "";
  const keys = Object.keys(map).sort();
  let s = "";
  for (const k of keys) {
    const arr = Array.isArray(map[k]) ? map[k] : [];
    s += k + "::";
    for (const f of arr) {
      if (!f) continue;
      s +=
        String(f.id ?? "") +
        "|" +
        String(f.name ?? "") +
        "|" +
        String(f.conversation_count ?? "") +
        ",";
    }
    s += "\n";
  }
  return s;
}

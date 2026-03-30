import { useState, useEffect, useRef, useCallback, useMemo } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { Check, X, Trash2, Download, FileText, Copy } from 'lucide-react';
import { useAuthContext, EditProfileModal } from '../userSystem/app/index.js';
import AccountMenu from '../components/AccountMenu';
import { ADMIN_USER_IDS } from '../constants.js';
import './Admin.css';

const API_BASE = '/api';
const DEFAULT_COLUMN_WIDTH = 150;

/** 终端一行安装：与 GET /api/cli/install?version=&variant= 配套（须已发布） */
function buildCliPinnedInstallCommand(apiBase, version, variant) {
  const b = String(apiBase || '').trim().replace(/\/$/, '');
  if (!b || version == null || variant == null) return '';
  const q = new URLSearchParams({ version: String(version), variant: String(variant) });
  return `curl -fsSL '${b}/api/cli/install?${q.toString()}' | bash`;
}

/** .zip 等：仅复制下载 URL 的 curl 示例 */
function buildCliDownloadCurlCommand(apiBase, filename) {
  const b = String(apiBase || '').trim().replace(/\/$/, '');
  const fn = String(filename || '').trim();
  if (!b || !fn) return '';
  const enc = encodeURIComponent(fn);
  const safeName = fn.replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  return `curl -fSL '${b}/api/cli/download/${enc}' -o "${safeName}"`;
}
/** 用户 / 对话 / 消息表第一列复选框固定宽度，不参与列宽拖拽与持久化 */
const CHECKBOX_COLUMN_WIDTH = 52;
/** 上下文压缩表列宽（无列宽拖拽） */
const CONTEXT_COMPRESS_COL_WIDTHS = [200, 120, 200, 72, 72, 220, 100, 160, 100];

function getContextCompressCellStyle(index) {
  const w = CONTEXT_COMPRESS_COL_WIDTHS[index] ?? DEFAULT_COLUMN_WIDTH;
  return { width: `${w}px`, minWidth: `${w}px` };
}

function parsePositiveInt(raw, fallback) {
  const n = parseInt(String(raw ?? ''), 10);
  if (!Number.isFinite(n) || n < 1) return fallback;
  return n;
}

function artifactEntryLines(entryOrObject) {
  if (!entryOrObject || typeof entryOrObject !== 'object') return [];
  const c = entryOrObject.changes;
  if (!Array.isArray(c)) return [];
  return c.map((x) => String(x ?? '').trim()).filter(Boolean);
}

/** artifact_changelog：整库数组（新）或单对象（旧），按该发行版本取说明条目 */
function artifactChangelogLinesForRelease(artifact, releaseVersion) {
  if (artifact == null) return [];
  if (Array.isArray(artifact)) {
    const ver = String(releaseVersion ?? '').trim();
    const entry = artifact.find((e) => e && String(e.version) === ver);
    return artifactEntryLines(entry);
  }
  return artifactEntryLines(artifact);
}

/** core_changelog 为 python_core/changelog.json 风格的数组，按随包 Core 版本取 changes */
function coreChangelogLinesForBundled(coreChangelog, bundledVersion) {
  const blocks = Array.isArray(coreChangelog) ? coreChangelog : [];
  const bcv = bundledVersion != null ? String(bundledVersion).trim() : '';
  if (bcv) {
    const hit = blocks.find((c) => c && String(c.version) === bcv);
    const ch = hit?.changes;
    return Array.isArray(ch) ? ch.map((x) => String(x ?? '').trim()).filter(Boolean) : [];
  }
  if (blocks.length === 1 && Array.isArray(blocks[0]?.changes)) {
    return blocks[0].changes.map((x) => String(x ?? '').trim()).filter(Boolean);
  }
  return [];
}

function desktopRowBuildChangelogMeta(row) {
  const win = row.win32;
  const dar = row.darwin;
  const winArt = artifactChangelogLinesForRelease(win?.artifact_changelog, row.version);
  const darArt = artifactChangelogLinesForRelease(dar?.artifact_changelog, row.version);
  const winStr = JSON.stringify(winArt);
  const darStr = JSON.stringify(darArt);
  const artifactSameAcrossPlatforms = winStr === darStr && (winArt.length > 0 || darArt.length > 0);
  const bcv = (win?.bundled_core_version || dar?.bundled_core_version || '').trim();
  const coreBlocks = win?.core_changelog ?? dar?.core_changelog;
  const coreLines = coreChangelogLinesForBundled(coreBlocks, bcv);
  const artifactCount = artifactSameAcrossPlatforms ? winArt.length : winArt.length + darArt.length;
  const totalCount = artifactCount + coreLines.length;
  const hasAny = totalCount > 0;
  return {
    winArt,
    darArt,
    artifactSameAcrossPlatforms,
    bcv,
    coreLines,
    hasAny,
    totalCount,
  };
}

function cliRowBuildChangelogMeta(r) {
  const art = artifactChangelogLinesForRelease(r?.artifact_changelog, r.version);
  const bcv = (r?.bundled_core_version || '').trim();
  const coreLines = coreChangelogLinesForBundled(r?.core_changelog, bcv);
  const totalCount = art.length + coreLines.length;
  return { art, bcv, coreLines, hasAny: totalCount > 0, totalCount };
}

/** 弹窗内：桌面或 CLI 的构建说明正文 */
function AdminReleaseChangelogModalBody({ kind, meta }) {
  if (kind === 'desktop') {
    const dMeta = meta;
    return (
      <div className="admin-release-changelog-modal-scroll">
        {!dMeta.hasAny ? (
          <p className="admin-release-changelog-empty">暂无上传的 artifact / Core 说明。</p>
        ) : (
          <>
            {dMeta.artifactSameAcrossPlatforms ? (
              <div className="admin-release-notes-section">
                <div className="admin-release-notes-section-title">桌面发行说明</div>
                <ul className="admin-release-notes-list">
                  {(dMeta.winArt.length ? dMeta.winArt : dMeta.darArt).map((line, i) => (
                    <li key={`a-${i}`}>{line}</li>
                  ))}
                </ul>
              </div>
            ) : (
              <>
                {dMeta.winArt.length > 0 ? (
                  <div className="admin-release-notes-section">
                    <div className="admin-release-notes-section-title">Windows 包（artifact）</div>
                    <ul className="admin-release-notes-list">
                      {dMeta.winArt.map((line, i) => (
                        <li key={`w-${i}`}>{line}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}
                {dMeta.darArt.length > 0 ? (
                  <div className="admin-release-notes-section">
                    <div className="admin-release-notes-section-title">Mac 包（artifact）</div>
                    <ul className="admin-release-notes-list">
                      {dMeta.darArt.map((line, i) => (
                        <li key={`m-${i}`}>{line}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}
              </>
            )}
            {dMeta.coreLines.length > 0 ? (
              <div className="admin-release-notes-section">
                <div className="admin-release-notes-section-title">
                  随包 Core{dMeta.bcv ? `（v${dMeta.bcv}）` : ''}
                </div>
                <ul className="admin-release-notes-list">
                  {dMeta.coreLines.map((line, i) => (
                    <li key={`c-${i}`}>{line}</li>
                  ))}
                </ul>
              </div>
            ) : null}
          </>
        )}
      </div>
    );
  }
  const cMeta = meta;
  return (
    <div className="admin-release-changelog-modal-scroll">
      {!cMeta.hasAny ? (
        <p className="admin-release-changelog-empty">暂无上传的 artifact / Core 说明。</p>
      ) : (
        <>
          {cMeta.art.length > 0 ? (
            <div className="admin-release-notes-section">
              <div className="admin-release-notes-section-title">CLI / Headless 发行说明</div>
              <ul className="admin-release-notes-list">
                {cMeta.art.map((line, i) => (
                  <li key={`a-${i}`}>{line}</li>
                ))}
              </ul>
            </div>
          ) : null}
          {cMeta.coreLines.length > 0 ? (
            <div className="admin-release-notes-section">
              <div className="admin-release-notes-section-title">
                随包 Core{cMeta.bcv ? `（v${cMeta.bcv}）` : ''}
              </div>
              <ul className="admin-release-notes-list">
                {cMeta.coreLines.map((line, i) => (
                  <li key={`c-${i}`}>{line}</li>
                ))}
              </ul>
            </div>
          ) : null}
        </>
      )}
    </div>
  );
}

export default function Admin() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { user, token, getAuthHeaders, logout, checkAuth } = useAuthContext();
  const [users, setUsers] = useState([]);
  const [conversations, setConversations] = useState([]);
  const [messages, setMessages] = useState([]);
  const [conversationsTotal, setConversationsTotal] = useState(0);
  const [messagesTotal, setMessagesTotal] = useState(0);
  const [conversationsPageMeta, setConversationsPageMeta] = useState({ page: 1, totalPages: 0 });
  const [messagesPageMeta, setMessagesPageMeta] = useState({ page: 1, totalPages: 0 });
  const [contextCompressItems, setContextCompressItems] = useState([]);
  const [contextCompressTotal, setContextCompressTotal] = useState(0);
  const [contextCompressPageMeta, setContextCompressPageMeta] = useState({ page: 1, totalPages: 0 });
  const [ccDetail, setCcDetail] = useState({
    open: false,
    loading: false,
    error: '',
    data: null,
  });
  const [desktopReleases, setDesktopReleases] = useState([]);
  const [androidReleases, setAndroidReleases] = useState([]);
  const [cliReleases, setCliReleases] = useState([]);
  /** 与 /api/cli/info 的 api_base 一致，用于拼用户可复制的安装命令 */
  const [cliPublicApiBase, setCliPublicApiBase] = useState('');
  const [cliInstallCmdCopyKey, setCliInstallCmdCopyKey] = useState('');
  const [copyUploadConfigFeedback, setCopyUploadConfigFeedback] = useState('');
  /** 弹窗查看构建说明：{ kind, title, meta } */
  const [releaseChangelogModal, setReleaseChangelogModal] = useState(null);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState('users'); // 'users', 'conversations', 'messages', 'contextCompress', 'resourceNodes', 'desktop', 'android', 'cli'
  const [resourceNodes, setResourceNodes] = useState([]);
  const [resourceNodesError, setResourceNodesError] = useState('');
  const [resourceNodeTestLoading, setResourceNodeTestLoading] = useState(false);
  const [resourceNodeTestResult, setResourceNodeTestResult] = useState(null);
  const [llmGatewayTestLoading, setLlmGatewayTestLoading] = useState(false);
  const [llmGatewayTestResult, setLlmGatewayTestResult] = useState(null);
  const [litellmTestLoading, setLitellmTestLoading] = useState(false);
  const [litellmTestResult, setLitellmTestResult] = useState(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [modalContent, setModalContent] = useState('');
  const [desktopDeletePending, setDesktopDeletePending] = useState(null); // { version, platform, platformLabel }
  const [androidDeletePending, setAndroidDeletePending] = useState(null); // { version }
  const [cliDeletePending, setCliDeletePending] = useState(null); // { version, variant }
  const [createUserModalOpen, setCreateUserModalOpen] = useState(false);
  const [createUserForm, setCreateUserForm] = useState({ id: '', password: '', nickname: '' });
  const [createUserError, setCreateUserError] = useState('');
  const [createUserSubmitting, setCreateUserSubmitting] = useState(false);
  const [profileEditUser, setProfileEditUser] = useState(null);

  // 筛选状态：{ 'users': { column: 'id', value: '' }, ... }
  const [filters, setFilters] = useState({
    users: { column: '', value: '' },
    conversations: { column: '', value: '' },
    messages: { column: '', value: '' },
    desktop: { column: '', value: '' },
    android: { column: '', value: '' },
    cli: { column: '', value: '' },
    contextCompress: { column: '', value: '' },
    resourceNodes: { column: '', value: '' },
  });
  // 筛选器展开状态
  const [filterExpanded, setFilterExpanded] = useState(false);
  
  // 多选状态：{ 'users': Set, 'conversations': Set, 'messages': Set }
  const [selectedItems, setSelectedItems] = useState({
    users: new Set(),
    conversations: new Set(),
    messages: new Set(),
  });
  
  // 删除进度状态
  const [deleteProgress, setDeleteProgress] = useState({
    show: false,
    current: 0,
    total: 0,
  });
  
  // 列宽状态：{ 'users-0': 150, 'users-1': 150, ... }
  const [columnWidths, setColumnWidths] = useState({});
  const draggingRef = useRef({
    isDragging: false,
    tableType: null,
    columnIndex: null,
    startX: 0,
    startWidth: 0,
  });
  const saveTimeoutRef = useRef(null);

  // 保存列宽到服务器
  const saveColumnWidths = useCallback(async (widths) => {
    try {
      await fetch(`${API_BASE}/admin/column-widths`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(widths),
      });
    } catch (error) {
      console.error('保存列宽失败:', error);
    }
  }, [getAuthHeaders]);

  // 拖拽中
  const handleResizeMove = useCallback((e) => {
    if (!draggingRef.current.isDragging) return;

    const { startX, startWidth, tableType, columnIndex } = draggingRef.current;
    const diff = e.clientX - startX;
    const newWidth = Math.max(50, startWidth + diff); // 最小宽度50px

    const key = `${tableType}-${columnIndex}`;
    setColumnWidths((prev) => {
      const newWidths = {
        ...prev,
        [key]: newWidth,
      };

      // 清除之前的保存定时器
      if (saveTimeoutRef.current) {
        clearTimeout(saveTimeoutRef.current);
      }

      // 使用防抖，延迟500ms保存
      saveTimeoutRef.current = setTimeout(() => {
        saveColumnWidths(newWidths);
      }, 500);

      return newWidths;
    });
  }, [saveColumnWidths]);

  // 结束拖拽
  const handleResizeEnd = useCallback(() => {
    draggingRef.current.isDragging = false;
    document.removeEventListener('mousemove', handleResizeMove);
    document.removeEventListener('mouseup', handleResizeEnd);
    document.body.style.cursor = '';
    document.body.style.userSelect = '';

    // 清除之前的保存定时器
    if (saveTimeoutRef.current) {
      clearTimeout(saveTimeoutRef.current);
    }

    // 立即保存列宽
    setColumnWidths((prev) => {
      saveColumnWidths(prev);
      return prev;
    });
  }, [handleResizeMove, saveColumnWidths]);

  // 加载桌面端版本列表
  const loadDesktopReleases = useCallback(async () => {
    try {
      const res = await fetch(`${API_BASE}/admin/desktop-releases`, { headers: getAuthHeaders() });
      if (res.ok) {
        const data = await res.json();
        setDesktopReleases(Array.isArray(data) ? data : []);
      }
    } catch (e) {
      console.error('加载桌面端版本失败:', e);
    }
  }, [getAuthHeaders]);

  // 加载 Android 版本列表
  const loadAndroidReleases = useCallback(async () => {
    try {
      const res = await fetch(`${API_BASE}/admin/android-releases`, { headers: getAuthHeaders() });
      if (res.ok) {
        const data = await res.json();
        setAndroidReleases(Array.isArray(data) ? data : []);
      }
    } catch (e) {
      console.error('加载 Android 版本失败:', e);
    }
  }, [getAuthHeaders]);

  // 一键复制上传配置（供粘贴到 FlopsDesktop 或 FlopsMobile 的 upload-config.json）
  const handleCopyUploadConfig = useCallback(async (target) => {
    const serverUrl = window.location.origin;
    const accessToken = token || '';
    const content = JSON.stringify(
      { FLOPS_SERVER_URL: serverUrl, FLOPS_ACCESS_TOKEN: accessToken },
      null,
      2,
    );
    const label =
      target === 'android' ? 'FlopsMobile' : target === 'cli' ? 'FlopsDesktop（yarn cli:build-upload）' : 'FlopsDesktop';
    try {
      await navigator.clipboard.writeText(content);
      setCopyUploadConfigFeedback(`已复制到剪贴板，请粘贴到 ${label}/upload-config.json`);
      setTimeout(() => setCopyUploadConfigFeedback(''), 3000);
    } catch (e) {
      setCopyUploadConfigFeedback('复制失败：' + (e.message || '无权限'));
    }
  }, [token]);

  // 设置桌面端版本发布状态（按平台）
  const setDesktopReleasePublished = useCallback(async (version, platform, published) => {
    try {
      const res = await fetch(`${API_BASE}/admin/desktop-releases/${encodeURIComponent(version)}`, {
        method: 'PATCH',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ published, platform }),
      });
      if (res.ok) await loadDesktopReleases();
    } catch (e) {
      console.error('设置发布状态失败:', e);
    }
  }, [getAuthHeaders, loadDesktopReleases]);

  // 删除桌面端某版本某平台记录
  const deleteDesktopRelease = useCallback(async (version, platform) => {
    try {
      const res = await fetch(`${API_BASE}/admin/desktop-releases/${encodeURIComponent(version)}`, {
        method: 'DELETE',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ platform }),
      });
      if (res.ok) {
        await loadDesktopReleases();
        setDesktopDeletePending(null);
      } else {
        const t = await res.text();
        console.error('删除失败:', res.status, t);
      }
    } catch (e) {
      console.error('删除桌面端版本失败:', e);
    }
  }, [getAuthHeaders, loadDesktopReleases]);

  // 设置 Android 版本发布状态
  const setAndroidReleasePublished = useCallback(async (version, published) => {
    try {
      const res = await fetch(`${API_BASE}/admin/android-releases/${encodeURIComponent(version)}`, {
        method: 'PATCH',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ published }),
      });
      if (res.ok) await loadAndroidReleases();
    } catch (e) {
      console.error('设置 Android 发布状态失败:', e);
    }
  }, [getAuthHeaders, loadAndroidReleases]);

  // 删除 Android 某版本记录
  const deleteAndroidRelease = useCallback(async (version) => {
    try {
      const res = await fetch(`${API_BASE}/admin/android-releases/${encodeURIComponent(version)}`, {
        method: 'DELETE',
        headers: getAuthHeaders(),
      });
      if (res.ok) {
        await loadAndroidReleases();
        setAndroidDeletePending(null);
      } else {
        const t = await res.text();
        console.error('删除 Android 版本失败:', res.status, t);
      }
    } catch (e) {
      console.error('删除 Android 版本失败:', e);
    }
  }, [getAuthHeaders, loadAndroidReleases]);

  const loadCliReleases = useCallback(async () => {
    try {
      const [listRes, infoRes] = await Promise.all([
        fetch(`${API_BASE}/admin/cli-releases`, { headers: getAuthHeaders() }),
        fetch(`${API_BASE}/cli/info`),
      ]);
      if (listRes.ok) {
        const data = await listRes.json();
        setCliReleases(Array.isArray(data) ? data : []);
      }
      if (infoRes.ok) {
        const info = await infoRes.json();
        const ab = info && typeof info.api_base === 'string' ? info.api_base.trim() : '';
        setCliPublicApiBase(ab);
      }
    } catch (e) {
      console.error('加载 CLI 版本失败:', e);
    }
  }, [getAuthHeaders]);

  const copyCliInstallCommand = useCallback(async (key, text) => {
    const cmd = String(text || '').trim();
    if (!cmd) return;
    try {
      await navigator.clipboard.writeText(cmd);
      setCliInstallCmdCopyKey(key);
      setTimeout(() => setCliInstallCmdCopyKey((k) => (k === key ? '' : k)), 1600);
    } catch {
      setCliInstallCmdCopyKey('');
    }
  }, []);

  const cliInstallCommandBase = useMemo(() => {
    if (cliPublicApiBase) return cliPublicApiBase;
    if (typeof window !== 'undefined' && window.location?.origin) return window.location.origin;
    return '';
  }, [cliPublicApiBase]);

  const setCliReleasePublished = useCallback(
    async (version, variant, published) => {
      try {
        const res = await fetch(`${API_BASE}/admin/cli-releases/${encodeURIComponent(version)}`, {
          method: 'PATCH',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ published, variant }),
        });
        if (res.ok) await loadCliReleases();
      } catch (e) {
        console.error('设置 CLI 发布状态失败:', e);
      }
    },
    [getAuthHeaders, loadCliReleases],
  );

  const deleteCliRelease = useCallback(
    async (version, variant) => {
      try {
        const res = await fetch(`${API_BASE}/admin/cli-releases/${encodeURIComponent(version)}`, {
          method: 'DELETE',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ variant }),
        });
        if (res.ok) {
          await loadCliReleases();
          setCliDeletePending(null);
        } else {
          const t = await res.text();
          console.error('删除 CLI 失败:', res.status, t);
        }
      } catch (e) {
        console.error('删除 CLI 版本失败:', e);
      }
    },
    [getAuthHeaders, loadCliReleases],
  );

  // 按版本聚合：每行一个版本，含 win32/darwin 就绪情况
  const desktopReleasesByVersion = useMemo(() => {
    const map = {};
    for (const r of desktopReleases) {
      if (!map[r.version]) map[r.version] = { version: r.version, win32: null, darwin: null, latestAt: '' };
      if (r.platform === 'win32') map[r.version].win32 = r;
      if (r.platform === 'darwin') map[r.version].darwin = r;
      const at = r.uploaded_at || r.release_date || '';
      if (at > (map[r.version].latestAt || '')) map[r.version].latestAt = at;
    }
    return Object.values(map).sort((a, b) => (b.latestAt || b.version).localeCompare(a.latestAt || a.version));
  }, [desktopReleases]);

  // 从URL参数初始化
  useEffect(() => {
    const tab = searchParams.get('tab') || 'users';
    setActiveTab(tab);
    
    const filterColumn = searchParams.get('filter_column') || '';
    const filterValue = searchParams.get('filter_value') || '';
    
    if (filterColumn || filterValue) {
      setFilters((prev) => ({
        ...prev,
        [tab]: { column: filterColumn, value: filterValue },
      }));
      setFilterExpanded(true);
    } else {
      setFilterExpanded(false);
    }
  }, []); // 只在组件挂载时执行一次

  // 更新URL参数（保留分页等其它 query）
  const updateSearchParams = useCallback((tab, filterColumn, filterValue) => {
    setSearchParams((prev) => {
      const params = new URLSearchParams(prev);
      if (tab) params.set('tab', tab);
      if (filterColumn) params.set('filter_column', filterColumn);
      else params.delete('filter_column');
      if (filterValue) params.set('filter_value', filterValue);
      else params.delete('filter_value');
      return params;
    });
  }, [setSearchParams]);

  const adminSetConvPage = useCallback(
    (nextPage) => {
      const p = Math.max(1, nextPage);
      setSearchParams((prev) => {
        const params = new URLSearchParams(prev);
        params.set('conv_page', String(p));
        return params;
      });
    },
    [setSearchParams],
  );

  const adminSetMsgPage = useCallback(
    (nextPage) => {
      const p = Math.max(1, nextPage);
      setSearchParams((prev) => {
        const params = new URLSearchParams(prev);
        params.set('msg_page', String(p));
        return params;
      });
    },
    [setSearchParams],
  );

  const adminSetCcPage = useCallback(
    (nextPage) => {
      const p = Math.max(1, nextPage);
      setSearchParams((prev) => {
        const params = new URLSearchParams(prev);
        params.set('cc_page', String(p));
        return params;
      });
    },
    [setSearchParams],
  );

  const loadContextCompress = useCallback(
    async (filterColumn, filterValue) => {
      try {
        setLoading(true);
        const requestedCcPage = parsePositiveInt(searchParams.get('cc_page'), 1);
        const requestedCcPageSize = parsePositiveInt(searchParams.get('cc_page_size'), 20);
        const p = new URLSearchParams();
        if (filterColumn) p.set('filter_column', filterColumn);
        if (filterValue) p.set('filter_value', filterValue);
        p.set('page', String(requestedCcPage));
        p.set('page_size', String(requestedCcPageSize));
        const res = await fetch(`${API_BASE}/admin/context-compress?${p}`, {
          headers: getAuthHeaders(),
        });
        if (res.ok) {
          const data = await res.json();
          setContextCompressItems(data.items ?? []);
          setContextCompressTotal(data.total ?? 0);
          setContextCompressPageMeta({
            page: data.page ?? 1,
            totalPages: data.total_pages ?? 0,
          });
          const eff = data.page;
          if (eff != null && eff !== requestedCcPage) {
            setSearchParams((prev) => {
              const params = new URLSearchParams(prev);
              params.set('cc_page', String(eff));
              return params;
            });
          }
        }
      } catch (error) {
        console.error('加载上下文压缩列表失败:', error);
      } finally {
        setLoading(false);
      }
    },
    [getAuthHeaders, searchParams, setSearchParams],
  );

  const openContextCompressDetail = useCallback(
    async (row) => {
      if (!row?.id || !row?.user_id) return;
      setCcDetail({ open: true, loading: true, error: '', data: null });
      try {
        const p = new URLSearchParams({
          conv_user_id: row.user_id,
          conversation_id: row.id,
        });
        const res = await fetch(`${API_BASE}/admin/context-compress/detail?${p}`, {
          headers: getAuthHeaders(),
        });
        if (!res.ok) {
          const t = await res.text();
          setCcDetail({
            open: true,
            loading: false,
            error: t || `HTTP ${res.status}`,
            data: null,
          });
          return;
        }
        const data = await res.json();
        setCcDetail({ open: true, loading: false, error: '', data });
      } catch (e) {
        setCcDetail({
          open: true,
          loading: false,
          error: e?.message || String(e),
          data: null,
        });
      }
    },
    [getAuthHeaders],
  );

  const closeContextCompressDetail = useCallback(() => {
    setCcDetail({ open: false, loading: false, error: '', data: null });
  }, []);

  const parseApiErrorDetail = async (res) => {
    try {
      const data = await res.json();
      if (typeof data.detail === 'string') return data.detail;
      if (Array.isArray(data.detail)) {
        return data.detail.map((d) => (typeof d === 'object' && d?.msg ? d.msg : String(d))).join('; ');
      }
    } catch {
      /* ignore */
    }
    return `请求失败 (${res.status})`;
  };

  const loadResourceNodes = useCallback(async () => {
    try {
      setLoading(true);
      setResourceNodesError('');
      const res = await fetch(`${API_BASE}/admin/resource-nodes`, { headers: getAuthHeaders() });
      if (!res.ok) {
        setResourceNodes([]);
        setResourceNodesError(await parseApiErrorDetail(res));
        return;
      }
      const data = await res.json();
      setResourceNodes(Array.isArray(data.nodes) ? data.nodes : []);
    } catch (e) {
      setResourceNodes([]);
      setResourceNodesError(e?.message || String(e));
    } finally {
      setLoading(false);
    }
  }, [getAuthHeaders]);

  /** 经服务端走 Resource Node → Ollama 发一条固定短提示，用于验证隧道与模型 */
  const runResourceNodeTestChat = useCallback(async () => {
    setResourceNodeTestLoading(true);
    setResourceNodeTestResult(null);
    try {
      let modelArg = null;
      const first = resourceNodes[0];
      if (first && Array.isArray(first.models) && first.models.length) {
        modelArg = String(first.models[0]).trim() || null;
      }
      const res = await fetch(`${API_BASE}/admin/resource-nodes/test-chat`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(modelArg ? { model: modelArg } : {}),
      });
      let data = {};
      try {
        data = await res.json();
      } catch {
        data = {};
      }
      if (!res.ok) {
        setResourceNodeTestResult({
          ok: false,
          error:
            typeof data.detail === 'string'
              ? data.detail
              : `请求失败 (${res.status})`,
        });
        return;
      }
      setResourceNodeTestResult(data);
    } catch (e) {
      setResourceNodeTestResult({ ok: false, error: e?.message || String(e) });
    } finally {
      setResourceNodeTestLoading(false);
    }
  }, [getAuthHeaders, resourceNodes]);

  /** 进程内走与 LiteLLM 相同的 POST /api/llm/v1/chat/completions（含网关 Bearer 鉴权） */
  const runLlmGatewayTestChat = useCallback(async () => {
    setLlmGatewayTestLoading(true);
    setLlmGatewayTestResult(null);
    try {
      let modelArg = null;
      const first = resourceNodes[0];
      if (first && Array.isArray(first.models) && first.models.length) {
        modelArg = String(first.models[0]).trim() || null;
      }
      const res = await fetch(`${API_BASE}/admin/llm-gateway/test-chat`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(modelArg ? { model: modelArg } : {}),
      });
      let data = {};
      try {
        data = await res.json();
      } catch {
        data = {};
      }
      if (!res.ok) {
        setLlmGatewayTestResult({
          ok: false,
          error:
            typeof data.detail === 'string'
              ? data.detail
              : `请求失败 (${res.status})`,
        });
        return;
      }
      setLlmGatewayTestResult(data);
    } catch (e) {
      setLlmGatewayTestResult({ ok: false, error: e?.message || String(e) });
    } finally {
      setLlmGatewayTestLoading(false);
    }
  }, [getAuthHeaders, resourceNodes]);

  /** 服务端用与主对话相同的 litellm.completion（非流式、无 tools） */
  const runLitellmTestChat = useCallback(async () => {
    setLitellmTestLoading(true);
    setLitellmTestResult(null);
    try {
      let logicalId = null;
      const first = resourceNodes[0];
      if (first && Array.isArray(first.models) && first.models.length) {
        const raw = String(first.models[0]).trim();
        if (raw) logicalId = raw.startsWith('flops/') ? raw : `flops/${raw}`;
      }
      const res = await fetch(`${API_BASE}/admin/llm-gateway/test-litellm`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(logicalId ? { logical_model_id: logicalId } : {}),
      });
      let data = {};
      try {
        data = await res.json();
      } catch {
        data = {};
      }
      if (!res.ok) {
        setLitellmTestResult({
          ok: false,
          error:
            typeof data.detail === 'string'
              ? data.detail
              : `请求失败 (${res.status})`,
        });
        return;
      }
      setLitellmTestResult(data);
    } catch (e) {
      setLitellmTestResult({ ok: false, error: e?.message || String(e) });
    } finally {
      setLitellmTestLoading(false);
    }
  }, [getAuthHeaders, resourceNodes]);

  // 加载数据的函数
  const loadData = useCallback(
    async (tab, filterColumn, filterValue) => {
      try {
        setLoading(true);
        const filterParams = new URLSearchParams();
        if (filterColumn) filterParams.set('filter_column', filterColumn);
        if (filterValue) filterParams.set('filter_value', filterValue);
        const filterQs = filterParams.toString();
        const usersSuffix = filterQs ? `?${filterQs}` : '';

        const requestedConvPage = parsePositiveInt(searchParams.get('conv_page'), 1);
        const requestedConvPageSize = parsePositiveInt(searchParams.get('conv_page_size'), 20);
        const requestedMsgPage = parsePositiveInt(searchParams.get('msg_page'), 1);
        const requestedMsgPageSize = parsePositiveInt(searchParams.get('msg_page_size'), 50);

        const convParams = new URLSearchParams(filterParams);
        convParams.set('page', String(requestedConvPage));
        convParams.set('page_size', String(requestedConvPageSize));
        const msgParams = new URLSearchParams(filterParams);
        msgParams.set('page', String(requestedMsgPage));
        msgParams.set('page_size', String(requestedMsgPageSize));

        const [usersResponse, conversationsResponse, messagesResponse, columnWidthsResponse] = await Promise.all([
          fetch(`${API_BASE}/admin/users${usersSuffix}`, {
            headers: getAuthHeaders(),
          }),
          fetch(`${API_BASE}/admin/conversations?${convParams.toString()}`, {
            headers: getAuthHeaders(),
          }),
          fetch(`${API_BASE}/admin/messages?${msgParams.toString()}`, {
            headers: getAuthHeaders(),
          }),
          fetch(`${API_BASE}/admin/column-widths`, {
            headers: getAuthHeaders(),
          }),
        ]);

        if (usersResponse.ok) {
          const usersData = await usersResponse.json();
          setUsers(usersData);
        }

        if (conversationsResponse.ok) {
          const conversationsData = await conversationsResponse.json();
          if (Array.isArray(conversationsData)) {
            setConversations([]);
            setConversationsTotal(0);
            setConversationsPageMeta({ page: 1, totalPages: 0 });
          } else {
            setConversations(conversationsData.items ?? []);
            setConversationsTotal(conversationsData.total ?? 0);
            setConversationsPageMeta({
              page: conversationsData.page ?? 1,
              totalPages: conversationsData.total_pages ?? 0,
            });
            const eff = conversationsData.page;
            if (eff != null && eff !== requestedConvPage) {
              setSearchParams((prev) => {
                const params = new URLSearchParams(prev);
                params.set('conv_page', String(eff));
                return params;
              });
            }
          }
        }

        if (messagesResponse.ok) {
          const messagesData = await messagesResponse.json();
          if (Array.isArray(messagesData)) {
            setMessages([]);
            setMessagesTotal(0);
            setMessagesPageMeta({ page: 1, totalPages: 0 });
          } else {
            setMessages(messagesData.items ?? []);
            setMessagesTotal(messagesData.total ?? 0);
            setMessagesPageMeta({
              page: messagesData.page ?? 1,
              totalPages: messagesData.total_pages ?? 0,
            });
            const eff = messagesData.page;
            if (eff != null && eff !== requestedMsgPage) {
              setSearchParams((prev) => {
                const params = new URLSearchParams(prev);
                params.set('msg_page', String(eff));
                return params;
              });
            }
          }
        }

        if (columnWidthsResponse.ok) {
          const columnWidthsData = await columnWidthsResponse.json();
          if (Object.keys(columnWidthsData).length > 0) {
            setColumnWidths(columnWidthsData);
          }
        }
      } catch (error) {
        console.error('加载数据失败:', error);
      } finally {
        setLoading(false);
      }
    },
    [getAuthHeaders, searchParams, setSearchParams],
  );

  const refreshAdminUsersList = useCallback(async () => {
    const uf = filters.users;
    const filterParams = new URLSearchParams();
    if (uf.column) filterParams.set('filter_column', uf.column);
    if (uf.value) filterParams.set('filter_value', uf.value);
    const usersQs = filterParams.toString();
    const listRes = await fetch(`${API_BASE}/admin/users${usersQs ? `?${usersQs}` : ''}`, {
      headers: getAuthHeaders(),
    });
    if (listRes.ok) {
      setUsers(await listRes.json());
    }
  }, [filters.users, getAuthHeaders]);

  useEffect(() => {
    // 检查用户是否是管理员
    if (!user || !ADMIN_USER_IDS.includes(user.id)) {
      navigate('/');
      return;
    }

    // 从URL参数获取筛选条件
    const tab = searchParams.get('tab') || 'users';
    const filterColumn = searchParams.get('filter_column') || '';
    const filterValue = searchParams.get('filter_value') || '';

    if (tab === 'desktop') {
      setLoading(false);
      loadDesktopReleases();
    } else if (tab === 'android') {
      setLoading(false);
      loadAndroidReleases();
    } else if (tab === 'cli') {
      setLoading(false);
      loadCliReleases();
    } else if (tab === 'resourceNodes') {
      loadResourceNodes();
    } else if (tab === 'contextCompress') {
      loadContextCompress(filterColumn, filterValue);
    } else {
      loadData(tab, filterColumn, filterValue);
    }

    // 清理函数：组件卸载时移除事件监听器
    return () => {
      document.removeEventListener('mousemove', handleResizeMove);
      document.removeEventListener('mouseup', handleResizeEnd);
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      // 清理保存定时器
      if (saveTimeoutRef.current) {
        clearTimeout(saveTimeoutRef.current);
      }
    };
  }, [
    user,
    navigate,
    getAuthHeaders,
    handleResizeMove,
    handleResizeEnd,
    loadData,
    searchParams,
    loadDesktopReleases,
    loadAndroidReleases,
    loadCliReleases,
    loadResourceNodes,
    loadContextCompress,
  ]);

  // 当筛选条件或tab变化时重新加载数据
  useEffect(() => {
    if (!user || !ADMIN_USER_IDS.includes(user.id)) return;

    const currentFilter = filters[activeTab];
    const filterColumn = (currentFilter && currentFilter.column) || '';
    const filterValue = (currentFilter && currentFilter.value) || '';

    if (activeTab === 'desktop') {
      loadDesktopReleases();
    } else if (activeTab === 'android') {
      loadAndroidReleases();
    } else if (activeTab === 'cli') {
      loadCliReleases();
    } else if (activeTab === 'resourceNodes') {
      loadResourceNodes();
    } else if (activeTab === 'contextCompress') {
      loadContextCompress(filterColumn, filterValue);
    } else {
      loadData(activeTab, filterColumn, filterValue);
    }
    updateSearchParams(activeTab, filterColumn, filterValue);
  }, [
    activeTab,
    filters,
    user,
    loadDesktopReleases,
    loadAndroidReleases,
    loadCliReleases,
    loadResourceNodes,
    loadContextCompress,
    loadData,
    updateSearchParams,
  ]);

  const handleBackToHome = () => {
    navigate('/');
  };

  const formatDate = (dateString) => {
    return new Date(dateString).toLocaleString('zh-CN', {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  };

  const handleShowSource = (data) => {
    setModalContent(JSON.stringify(data, null, 2));
    setModalOpen(true);
  };

  const handleCloseModal = () => {
    setModalOpen(false);
    setModalContent('');
  };

  const openCreateUserModal = () => {
    setCreateUserForm({ id: '', password: '', nickname: '' });
    setCreateUserError('');
    setCreateUserModalOpen(true);
  };

  const closeCreateUserModal = () => {
    setCreateUserModalOpen(false);
    setCreateUserError('');
    setCreateUserSubmitting(false);
  };

  const handleCreateUserSubmit = async (e) => {
    e.preventDefault();
    setCreateUserError('');
    const id = createUserForm.id.trim();
    const password = createUserForm.password;
    const nickname = createUserForm.nickname.trim();
    if (!id) {
      setCreateUserError('请填写用户 ID');
      return;
    }
    if (!password) {
      setCreateUserError('请填写密码');
      return;
    }
    setCreateUserSubmitting(true);
    try {
      const res = await fetch(`${API_BASE}/admin/users`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          id,
          password,
          ...(nickname ? { nickname } : {}),
        }),
      });
      if (!res.ok) {
        setCreateUserError(await parseApiErrorDetail(res));
        return;
      }
      const uf = filters.users;
      const filterParams = new URLSearchParams();
      if (uf.column) filterParams.set('filter_column', uf.column);
      if (uf.value) filterParams.set('filter_value', uf.value);
      const usersQs = filterParams.toString();
      const listRes = await fetch(`${API_BASE}/admin/users${usersQs ? `?${usersQs}` : ''}`, {
        headers: getAuthHeaders(),
      });
      if (listRes.ok) {
        const usersData = await listRes.json();
        setUsers(usersData);
      }
      closeCreateUserModal();
    } catch (err) {
      setCreateUserError(err?.message || String(err));
    } finally {
      setCreateUserSubmitting(false);
    }
  };

  // 处理筛选变化
  const handleFilterChange = (tab, column, value) => {
    setFilters((prev) => ({
      ...prev,
      [tab]: { column, value },
    }));
    setSearchParams((prev) => {
      const params = new URLSearchParams(prev);
      params.set('conv_page', '1');
      params.set('msg_page', '1');
      params.set('cc_page', '1');
      return params;
    });
    // 如果有筛选条件，自动展开
    if (column || value) {
      setFilterExpanded(true);
    }
  };

  // 切换筛选器展开/折叠
  const toggleFilter = () => {
    setFilterExpanded(!filterExpanded);
  };

  // 处理tab切换
  const handleTabChange = (tab) => {
    setActiveTab(tab);
    const tabFilters = filters[tab];
    // 如果新tab没有筛选条件，折叠筛选器
    if (!tabFilters || (!tabFilters.column && !tabFilters.value)) {
      setFilterExpanded(false);
    } else {
      setFilterExpanded(true);
    }
    // 清空选择
    setSelectedItems((prev) => ({
      ...prev,
      [tab]: new Set(),
    }));
    updateSearchParams(tab, tabFilters ? tabFilters.column : '', tabFilters ? tabFilters.value : '');
  };

  // 处理查看对话内容
  const handleViewConversationMessages = (conversationId) => {
    setActiveTab('messages');
    handleFilterChange('messages', 'conversation_id', conversationId);
    updateSearchParams('messages', 'conversation_id', conversationId);
  };

  // 处理单项选择
  const handleItemSelect = (tab, itemId, checked) => {
    setSelectedItems((prev) => {
      const newSet = new Set(prev[tab]);
      if (checked) {
        newSet.add(itemId);
      } else {
        newSet.delete(itemId);
      }
      return {
        ...prev,
        [tab]: newSet,
      };
    });
  };

  // 处理全选/取消全选
  const handleSelectAll = (tab, items, checked) => {
    setSelectedItems((prev) => {
      const newSet = checked ? new Set(items.map(item => item.id)) : new Set();
      return {
        ...prev,
        [tab]: newSet,
      };
    });
  };

  // 批量删除（仅对话表）
  const handleBatchDelete = async () => {
    if (activeTab !== 'conversations') return;
    
    const selectedIds = Array.from(selectedItems.conversations);
    if (selectedIds.length === 0) return;

    if (!confirm(`确定要删除选中的 ${selectedIds.length} 个对话吗？`)) return;

    // 如果超过一个，显示进度条
    const showProgress = selectedIds.length > 1;
    if (showProgress) {
      setDeleteProgress({
        show: true,
        current: 0,
        total: selectedIds.length,
      });
    }

    try {
      // 逐个删除
      for (let i = 0; i < selectedIds.length; i++) {
        const conversationId = selectedIds[i];
        try {
          const response = await fetch(`${API_BASE}/conversations/${conversationId}`, {
            method: 'DELETE',
            headers: getAuthHeaders(),
          });
          if (!response.ok) {
            console.error(`删除对话 ${conversationId} 失败`);
          }
        } catch (error) {
          console.error(`删除对话 ${conversationId} 时出错:`, error);
        }
        
        // 更新进度
        if (showProgress) {
          setDeleteProgress({
            show: true,
            current: i + 1,
            total: selectedIds.length,
          });
        }
      }

      // 清空选择
      setSelectedItems((prev) => ({
        ...prev,
        conversations: new Set(),
      }));

      // 隐藏进度条
      if (showProgress) {
        setDeleteProgress({
          show: false,
          current: 0,
          total: 0,
        });
      }

      // 重新加载数据
      const currentFilter = filters[activeTab];
      await loadData(activeTab, currentFilter.column, currentFilter.value);
    } catch (error) {
      console.error('批量删除失败:', error);
      // 出错时也隐藏进度条
      setDeleteProgress({
        show: false,
        current: 0,
        total: 0,
      });
    }
  };

  // 获取当前选中的数量（桌面端等无多选的 tab 无 selectedItems[tab]，返回 0）
  const getSelectedCount = (tab) => {
    const set = selectedItems[tab];
    return set ? set.size : 0;
  };

  // 获取列宽
  const getColumnWidth = useCallback((tableType, columnIndex) => {
    if (
      columnIndex === 0 &&
      (tableType === 'users' || tableType === 'conversations' || tableType === 'messages')
    ) {
      return CHECKBOX_COLUMN_WIDTH;
    }
    const key = `${tableType}-${columnIndex}`;
    return columnWidths[key] || DEFAULT_COLUMN_WIDTH;
  }, [columnWidths]);

  const getSelectionTableCellStyle = (tableType, col, columnIndex) => {
    const w = getColumnWidth(tableType, columnIndex);
    const style = { width: `${w}px`, minWidth: `${w}px` };
    if (col.key === 'checkbox') {
      style.maxWidth = `${w}px`;
    }
    return style;
  };

  // 开始拖拽
  const handleResizeStart = (e, tableType, columnIndex) => {
    e.preventDefault();
    e.stopPropagation();
    if (
      columnIndex === 0 &&
      (tableType === 'users' || tableType === 'conversations' || tableType === 'messages')
    ) {
      return;
    }
    
    const startWidth = getColumnWidth(tableType, columnIndex);
    draggingRef.current = {
      isDragging: true,
      tableType,
      columnIndex,
      startX: e.clientX,
      startWidth,
    };

    document.addEventListener('mousemove', handleResizeMove);
    document.addEventListener('mouseup', handleResizeEnd);
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
  };

  // 用户列表列配置
  const userColumns = [
    { key: 'checkbox', label: '' },
    { key: 'id', label: 'ID' },
    { key: 'nickname', label: '昵称' },
    { key: 'avatar', label: '头像' },
    { key: 'editProfile', label: '资料' },
    { key: 'source', label: '源码' },
  ];

  // 对话列表列配置
  const conversationColumns = [
    { key: 'checkbox', label: '' },
    { key: 'id', label: '对话ID' },
    { key: 'user_id', label: '用户ID' },
    { key: 'title', label: '标题' },
    { key: 'message_count', label: '消息数' },
    { key: 'created_at', label: '创建时间' },
    { key: 'updated_at', label: '更新时间' },
    { key: 'source', label: '源码' },
    { key: 'view', label: '查看内容' },
  ];

  // 消息列表列配置
  const messageColumns = [
    { key: 'checkbox', label: '' },
    { key: 'id', label: '消息ID' },
    { key: 'conversation_id', label: '对话ID' },
    { key: 'user_id', label: '用户ID' },
    { key: 'index', label: '索引' },
    { key: 'role', label: '角色' },
    { key: 'content', label: '内容' },
    { key: 'source', label: '源码' },
  ];

  const contextCompressColumns = [
    { key: 'id', label: '对话ID' },
    { key: 'user_id', label: '用户ID' },
    { key: 'title', label: '标题' },
    { key: 'message_count', label: '消息数' },
    { key: 'archive_count', label: '归档条数' },
    { key: 'active_context_summary_id', label: '当前摘要 ID' },
    { key: 'covers_exclusive_end', label: '覆盖至下标' },
    { key: 'updated_at', label: '更新时间' },
    { key: 'detail', label: '归档详情' },
  ];

  // 获取可筛选的列
  const getFilterableColumns = (tab) => {
    if (tab === 'users') {
      return [
        { value: 'id', label: 'ID' },
        { value: 'nickname', label: '昵称' },
      ];
    } else if (tab === 'conversations') {
      return [
        { value: 'id', label: '对话ID' },
        { value: 'user_id', label: '用户ID' },
        { value: 'title', label: '标题' },
      ];
    } else if (tab === 'messages') {
      return [
        { value: 'conversation_id', label: '对话ID' },
        { value: 'user_id', label: '用户ID' },
        { value: 'role', label: '角色' },
      ];
    } else if (tab === 'contextCompress') {
      return [
        { value: 'id', label: '对话ID' },
        { value: 'user_id', label: '用户ID' },
        { value: 'title', label: '标题' },
        { value: 'active_context_summary_id', label: '当前摘要 ID' },
        { value: 'archive_count', label: '归档条数' },
      ];
    }
    return [];
  };

  return (
    <div className="admin-container">
      <div className="admin-header">
        <h1>管理员面板</h1>
        <div className="admin-header-actions">
          <button onClick={handleBackToHome} className="back-button">返回首页</button>
          <AccountMenu user={user} onLogout={logout} className="admin-account-menu" />
        </div>
      </div>

      <div className="admin-body">
        <aside className="admin-sidebar" aria-label="管理模块">
          <nav className="admin-tabs admin-tabs--sidebar">
            <button
              type="button"
              className={`tab-button ${activeTab === 'users' ? 'active' : ''}`}
              onClick={() => handleTabChange('users')}
            >
              用户列表 ({users.length})
            </button>
            <button
              type="button"
              className={`tab-button ${activeTab === 'conversations' ? 'active' : ''}`}
              onClick={() => handleTabChange('conversations')}
            >
              对话列表 ({conversationsTotal})
            </button>
            <button
              type="button"
              className={`tab-button ${activeTab === 'messages' ? 'active' : ''}`}
              onClick={() => handleTabChange('messages')}
            >
              消息列表 ({messagesTotal})
            </button>
            <button
              type="button"
              className={`tab-button ${activeTab === 'contextCompress' ? 'active' : ''}`}
              onClick={() => handleTabChange('contextCompress')}
            >
              上下文压缩 ({contextCompressTotal})
            </button>
            <button
              type="button"
              className={`tab-button ${activeTab === 'resourceNodes' ? 'active' : ''}`}
              onClick={() => handleTabChange('resourceNodes')}
            >
              资源节点 ({resourceNodes.length})
            </button>
            <button
              type="button"
              className={`tab-button ${activeTab === 'desktop' ? 'active' : ''}`}
              onClick={() => handleTabChange('desktop')}
            >
              桌面端版本 ({desktopReleasesByVersion.length})
            </button>
            <button
              type="button"
              className={`tab-button ${activeTab === 'android' ? 'active' : ''}`}
              onClick={() => handleTabChange('android')}
            >
              Android 版本 ({androidReleases.length})
            </button>
            <button
              type="button"
              className={`tab-button ${activeTab === 'cli' ? 'active' : ''}`}
              onClick={() => handleTabChange('cli')}
            >
              CLI / Headless ({cliReleases.length})
            </button>
          </nav>
        </aside>
        <div className="admin-main">
      {/* 筛选UI */}
      <div className="admin-filters">
        <div className="filter-row">
          <div className="filter-row-left filter-row-left--with-actions">
            {activeTab === 'resourceNodes' ? (
              <div
                className="admin-resource-nodes-toolbar"
                style={{ display: 'flex', flexDirection: 'column', gap: 10, alignItems: 'flex-start', width: '100%' }}
              >
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
                  <button
                    type="button"
                    className="filter-toggle-button"
                    onClick={() => loadResourceNodes()}
                    disabled={loading}
                  >
                    刷新节点列表
                  </button>
                  <button
                    type="button"
                    className="filter-toggle-button"
                    onClick={() => runResourceNodeTestChat()}
                    disabled={loading || resourceNodeTestLoading}
                    title="经服务端代理向第一个可用模型发固定短句（非流式）；优先使用表格第一行第一个模型名"
                  >
                    {resourceNodeTestLoading ? '测试中…' : '测试回复'}
                  </button>
                  <button
                    type="button"
                    className="filter-toggle-button"
                    onClick={() => runLlmGatewayTestChat()}
                    disabled={loading || llmGatewayTestLoading}
                    title="调用 OpenAI 兼容网关 POST /api/llm/v1/chat/completions（进程内 ASGI，与 LiteLLM 路径一致；若配置了 FLOPS_RESOURCE_LLM_API_KEY 会自动带 Bearer）"
                  >
                    {llmGatewayTestLoading ? '网关测试中…' : '测试 LLM HTTP 网关'}
                  </button>
                  <button
                    type="button"
                    className="filter-toggle-button"
                    onClick={() => runLitellmTestChat()}
                    disabled={loading || litellmTestLoading}
                    title="服务端 litellm.completion（与 chat_v2 主模型调用方式一致，非流式）；logical_model_id 默认 flops/表格首行模型"
                  >
                    {litellmTestLoading ? 'LiteLLM 测试中…' : '测试 LiteLLM（主对话同款）'}
                  </button>
                  <span className="admin-copy-config-feedback" style={{ marginLeft: 4 }}>
                    当前 WebSocket 在线且已向服务端 REGISTER 的 Resource Node（通常为 Electron + 本机 Ollama）。
                  </span>
                </div>
                {resourceNodeTestResult ? (
                  <div
                    className="admin-resource-node-test-result"
                    style={{
                      padding: '10px 12px',
                      borderRadius: 8,
                      background: 'var(--admin-muted-bg, rgba(0,0,0,0.06))',
                      fontSize: 13,
                      lineHeight: 1.5,
                      maxWidth: '100%',
                      wordBreak: 'break-word',
                    }}
                  >
                    {resourceNodeTestResult.ok ? (
                      <>
                        <div>
                          <strong>模型</strong>：{resourceNodeTestResult.model || '—'}
                        </div>
                        <div style={{ marginTop: 6 }}>
                          <strong>回复</strong>：{resourceNodeTestResult.reply ?? '—'}
                        </div>
                      </>
                    ) : (
                      <>
                        <div style={{ color: '#c62828' }}>
                          <strong>失败</strong>
                          {resourceNodeTestResult.model ? `（${resourceNodeTestResult.model}）` : ''}
                        </div>
                        <div style={{ marginTop: 6 }}>
                          {typeof resourceNodeTestResult.error === 'object'
                            ? JSON.stringify(resourceNodeTestResult.error, null, 2)
                            : String(resourceNodeTestResult.error || '未知错误')}
                        </div>
                        {resourceNodeTestResult.upstream_status != null ? (
                          <div style={{ marginTop: 6, opacity: 0.85 }}>
                            上游 HTTP：{resourceNodeTestResult.upstream_status}
                          </div>
                        ) : null}
                      </>
                    )}
                  </div>
                ) : null}
                {llmGatewayTestResult ? (
                  <div
                    className="admin-llm-gateway-test-result"
                    style={{
                      padding: '10px 12px',
                      borderRadius: 8,
                      background: 'var(--admin-muted-bg, rgba(0,0,0,0.06))',
                      fontSize: 13,
                      lineHeight: 1.5,
                      maxWidth: '100%',
                      wordBreak: 'break-word',
                    }}
                  >
                    <div style={{ marginBottom: 6, opacity: 0.85 }}>
                      <strong>LLM HTTP 网关</strong>
                      {llmGatewayTestResult.path ? ` ${llmGatewayTestResult.path}` : ' /api/llm/v1/chat/completions'}
                      {llmGatewayTestResult.via ? `（${llmGatewayTestResult.via}）` : ''}
                      {llmGatewayTestResult.http_status != null
                        ? ` · HTTP ${llmGatewayTestResult.http_status}`
                        : ''}
                    </div>
                    {llmGatewayTestResult.ok ? (
                      <>
                        <div>
                          <strong>请求 model</strong>：{llmGatewayTestResult.model_sent || '—'}
                        </div>
                        <div style={{ marginTop: 6 }}>
                          <strong>回复</strong>：{llmGatewayTestResult.reply ?? '—'}
                        </div>
                      </>
                    ) : (
                      <>
                        <div style={{ color: '#c62828' }}>
                          <strong>失败</strong>
                          {llmGatewayTestResult.model_sent ? `（${llmGatewayTestResult.model_sent}）` : ''}
                        </div>
                        <div style={{ marginTop: 6 }}>
                          {typeof llmGatewayTestResult.error === 'object'
                            ? JSON.stringify(llmGatewayTestResult.error, null, 2)
                            : String(llmGatewayTestResult.error || '未知错误')}
                        </div>
                      </>
                    )}
                  </div>
                ) : null}
                {litellmTestResult ? (
                  <div
                    className="admin-litellm-test-result"
                    style={{
                      padding: '10px 12px',
                      borderRadius: 8,
                      background: 'var(--admin-muted-bg, rgba(0,0,0,0.06))',
                      fontSize: 13,
                      lineHeight: 1.5,
                      maxWidth: '100%',
                      wordBreak: 'break-word',
                    }}
                  >
                    <div style={{ marginBottom: 6, opacity: 0.85 }}>
                      <strong>LiteLLM</strong>
                      {litellmTestResult.via ? `（${litellmTestResult.via}）` : ''}
                    </div>
                    {litellmTestResult.ok ? (
                      <>
                        <div>
                          <strong>逻辑模型</strong>：{litellmTestResult.logical_model_id || '—'}
                        </div>
                        <div style={{ marginTop: 4 }}>
                          <strong>litellm model</strong>：{litellmTestResult.litellm_model || '—'}
                        </div>
                        {litellmTestResult.litellm_kwargs_preview &&
                        Object.keys(litellmTestResult.litellm_kwargs_preview).length > 0 ? (
                          <div style={{ marginTop: 6, opacity: 0.9, fontSize: 12 }}>
                            <strong>kwargs（无 api_key）</strong>：
                            <pre style={{ margin: '6px 0 0', whiteSpace: 'pre-wrap' }}>
                              {JSON.stringify(litellmTestResult.litellm_kwargs_preview, null, 2)}
                            </pre>
                          </div>
                        ) : null}
                        <div style={{ marginTop: 6 }}>
                          <strong>回复</strong>：{litellmTestResult.reply ?? '—'}
                        </div>
                      </>
                    ) : (
                      <>
                        <div style={{ color: '#c62828' }}>
                          <strong>失败</strong>
                          {litellmTestResult.logical_model_id
                            ? `（${litellmTestResult.logical_model_id}）`
                            : ''}
                        </div>
                        <div style={{ marginTop: 6 }}>
                          {typeof litellmTestResult.error === 'object'
                            ? JSON.stringify(litellmTestResult.error, null, 2)
                            : String(litellmTestResult.error || '未知错误')}
                        </div>
                        {litellmTestResult.litellm_model ? (
                          <div style={{ marginTop: 6, fontSize: 12, opacity: 0.9 }}>
                            litellm model：{litellmTestResult.litellm_model}
                          </div>
                        ) : null}
                        {litellmTestResult.litellm_kwargs_preview &&
                        Object.keys(litellmTestResult.litellm_kwargs_preview).length > 0 ? (
                          <pre style={{ marginTop: 6, fontSize: 12, whiteSpace: 'pre-wrap' }}>
                            {JSON.stringify(litellmTestResult.litellm_kwargs_preview, null, 2)}
                          </pre>
                        ) : null}
                      </>
                    )}
                  </div>
                ) : null}
              </div>
            ) : (!filterExpanded && !filters[activeTab].column && !filters[activeTab].value) ? (
              <button
                onClick={toggleFilter}
                className="filter-toggle-button"
              >
                筛选
              </button>
            ) : (
              <div className="filter-controls">
                <label>按列筛选：</label>
                <select
                  value={filters[activeTab].column}
                  onChange={(e) => handleFilterChange(activeTab, e.target.value, filters[activeTab].value)}
                  className="filter-select"
                >
                  <option value="">-- 选择列 --</option>
                  {getFilterableColumns(activeTab).map((col) => (
                    <option key={col.value} value={col.value}>
                      {col.label}
                    </option>
                  ))}
                </select>
                <label>等于：</label>
                <input
                  type="text"
                  value={filters[activeTab].value}
                  onChange={(e) => handleFilterChange(activeTab, filters[activeTab].column, e.target.value)}
                  placeholder="输入筛选值"
                  className="filter-input"
                  disabled={!filters[activeTab].column}
                />
                {filters[activeTab].column && filters[activeTab].value && (
                  <button
                    onClick={() => {
                      handleFilterChange(activeTab, '', '');
                      setFilterExpanded(false);
                    }}
                    className="filter-clear-button"
                  >
                    清除筛选
                  </button>
                )}
                {(!filters[activeTab].column && !filters[activeTab].value) && (
                  <button
                    onClick={toggleFilter}
                    className="filter-collapse-button"
                  >
                    收起
                  </button>
                )}
              </div>
            )}
            {activeTab === 'users' && (
              <button
                type="button"
                className="admin-create-user-button"
                onClick={openCreateUserModal}
              >
                创建用户
              </button>
            )}
          </div>
          {((activeTab === 'desktop' || activeTab === 'android' || activeTab === 'cli') ||
            getSelectedCount(activeTab) > 0) && (
            <div className="filter-row-trailing">
              {(activeTab === 'desktop' || activeTab === 'android' || activeTab === 'cli') && (
                <div className="filter-row-right">
                  <button
                    type="button"
                    className="admin-filter-copy-config-btn"
                    onClick={() => handleCopyUploadConfig(activeTab)}
                    disabled={!token}
                    title={
                      token
                        ? `复制为 ${
                            activeTab === 'android' ? 'FlopsMobile' : 'FlopsDesktop'
                          }/upload-config.json 内容`
                        : '请先登录'
                    }
                  >
                    复制上传配置
                  </button>
                  {copyUploadConfigFeedback ? (
                    <span className="admin-copy-config-feedback">{copyUploadConfigFeedback}</span>
                  ) : null}
                </div>
              )}
              {getSelectedCount(activeTab) > 0 && (
                <button
                  type="button"
                  onClick={handleBatchDelete}
                  disabled={activeTab !== 'conversations' || deleteProgress.show}
                  className={`batch-delete-button ${activeTab !== 'conversations' ? 'disabled' : ''}`}
                  title={activeTab !== 'conversations' ? '仅对话表支持批量删除' : `删除选中的 ${getSelectedCount(activeTab)} 项`}
                >
                  批量删除 ({getSelectedCount(activeTab)})
                </button>
              )}
            </div>
          )}
        </div>
        {/* 删除进度条 */}
        {deleteProgress.show && (
          <div className="delete-progress-container">
            <div className="delete-progress-info">
              <span>正在删除：{deleteProgress.current} / {deleteProgress.total}</span>
            </div>
            <div className="delete-progress-bar">
              <div
                className="delete-progress-fill"
                style={{ width: `${(deleteProgress.current / deleteProgress.total) * 100}%` }}
              />
            </div>
          </div>
        )}
      </div>

      <div className="admin-content">
        {loading ? (
          <div className="loading">加载中...</div>
        ) : (
          <div className="admin-content-body">
            {activeTab === 'resourceNodes' && (
              <div className="admin-table-panel admin-table-panel--compact">
                {resourceNodesError ? (
                  <div className="admin-resource-nodes-error" style={{ marginBottom: 12, color: '#c62828' }}>
                    {resourceNodesError}
                  </div>
                ) : null}
                <div className="admin-table-panel-scroll flex-table-container--compact">
                  <div className="flex-table">
                    <div className="flex-table-header">
                      <div
                        className="flex-table-cell flex-table-header-cell"
                        style={{ width: 56, minWidth: 56 }}
                      >
                        #
                      </div>
                      <div
                        className="flex-table-cell flex-table-header-cell"
                        style={{ width: 240, minWidth: 140 }}
                      >
                        node_id
                      </div>
                      <div className="flex-table-cell flex-table-header-cell" style={{ minWidth: 200, flex: 1 }}>
                        模型（REGISTER 上报）
                      </div>
                    </div>
                    <div className="flex-table-body">
                      {resourceNodes.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                            暂无在线节点（请确认 Electron Resource Node 已连上 WebSocket 并完成 REGISTER）
                          </div>
                        </div>
                      ) : (
                        resourceNodes.map((row) => (
                          <div key={`${row.node_id}-${row.index}`} className="flex-table-row">
                            <div className="flex-table-cell" style={{ width: 56 }}>
                              {row.index}
                            </div>
                            <div
                              className="flex-table-cell"
                              style={{ width: 240, wordBreak: 'break-all' }}
                            >
                              {row.node_id}
                            </div>
                            <div className="flex-table-cell" style={{ flex: 1, wordBreak: 'break-word' }}>
                              {(row.models || []).length ? (row.models || []).join(', ') : '—'}
                            </div>
                          </div>
                        ))
                      )}
                    </div>
                  </div>
                </div>
              </div>
            )}
            {activeTab === 'users' && (
              <div className="admin-table-panel admin-table-panel--compact">
                <div className="admin-table-panel-scroll flex-table-container--compact">
                  <div className="flex-table">
                  {/* 表头 */}
                  <div className="flex-table-header">
                    {userColumns.map((col, index) => (
                      <div
                        key={col.key}
                        className={`flex-table-cell flex-table-header-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                        style={getSelectionTableCellStyle('users', col, index)}
                      >
                        {col.key === 'checkbox' ? (
                          <input
                            type="checkbox"
                            checked={users.length > 0 && users.every(u => selectedItems.users.has(u.id))}
                            onChange={(e) => handleSelectAll('users', users, e.target.checked)}
                            title="全选/取消全选"
                          />
                        ) : (
                          <span>{col.label}</span>
                        )}
                        {index < userColumns.length - 1 && col.key !== 'checkbox' && (
                          <div
                            className="resizer"
                            onMouseDown={(e) => handleResizeStart(e, 'users', index)}
                          />
                        )}
                      </div>
                    ))}
                  </div>
                  {/* 表体 */}
                  <div className="flex-table-body">
                    {users.length === 0 ? (
                      <div className="flex-table-row empty-row">
                        <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                          暂无用户
                        </div>
                      </div>
                    ) : (
                      users.map((u) => (
                        <div key={u.id} className="flex-table-row">
                          {userColumns.map((col, index) => (
                            <div
                              key={col.key}
                              className={`flex-table-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                              style={getSelectionTableCellStyle('users', col, index)}
                            >
                              {col.key === 'checkbox' && (
                                <input
                                  type="checkbox"
                                  checked={selectedItems.users.has(u.id)}
                                  onChange={(e) => handleItemSelect('users', u.id, e.target.checked)}
                                />
                              )}
                              {col.key === 'id' && u.id}
                              {col.key === 'nickname' && (u.nickname || '-')}
                              {col.key === 'avatar' && (
                                u.avatarUrl ? (
                                  <img src={u.avatarUrl} alt="avatar" className="avatar-img" />
                                ) : (
                                  '-'
                                )
                              )}
                              {col.key === 'editProfile' && (
                                <button
                                  type="button"
                                  className="source-button"
                                  onClick={() => setProfileEditUser(u)}
                                  title="编辑昵称与头像"
                                >
                                  编辑
                                </button>
                              )}
                              {col.key === 'source' && (
                                <button
                                  className="source-button"
                                  onClick={() => handleShowSource(u)}
                                  title="查看源码"
                                >
                                  {'</>'}
                                </button>
                              )}
                            </div>
                          ))}
                        </div>
                      ))
                    )}
                  </div>
                </div>
                </div>
              </div>
            )}

            {activeTab === 'conversations' && (
              <div className="admin-table-panel admin-table-panel--compact">
                <div className="admin-table-panel-scroll flex-table-container--compact">
                  <div className="flex-table">
                  {/* 表头 */}
                  <div className="flex-table-header">
                    {conversationColumns.map((col, index) => (
                      <div
                        key={col.key}
                        className={`flex-table-cell flex-table-header-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                        style={getSelectionTableCellStyle('conversations', col, index)}
                      >
                        {col.key === 'checkbox' ? (
                          <input
                            type="checkbox"
                            checked={conversations.length > 0 && conversations.every(conv => selectedItems.conversations.has(conv.id))}
                            onChange={(e) => handleSelectAll('conversations', conversations, e.target.checked)}
                            title="全选/取消全选"
                          />
                        ) : (
                          <span>{col.label}</span>
                        )}
                        {index < conversationColumns.length - 1 && col.key !== 'checkbox' && (
                          <div
                            className="resizer"
                            onMouseDown={(e) => handleResizeStart(e, 'conversations', index)}
                          />
                        )}
                      </div>
                    ))}
                  </div>
                  {/* 表体 */}
                  <div className="flex-table-body">
                    {conversations.length === 0 ? (
                      <div className="flex-table-row empty-row">
                        <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                          暂无对话
                        </div>
                      </div>
                    ) : (
                      conversations.map((conv) => (
                        <div key={conv.id} className="flex-table-row">
                          {conversationColumns.map((col, index) => (
                            <div
                              key={col.key}
                              className={`flex-table-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                              style={getSelectionTableCellStyle('conversations', col, index)}
                            >
                              {col.key === 'checkbox' && (
                                <input
                                  type="checkbox"
                                  checked={selectedItems.conversations.has(conv.id)}
                                  onChange={(e) => handleItemSelect('conversations', conv.id, e.target.checked)}
                                />
                              )}
                              {col.key === 'id' && <span className="conversation-id">{conv.id}</span>}
                              {col.key === 'user_id' && conv.user_id}
                              {col.key === 'title' && (conv.title || '新对话')}
                              {col.key === 'message_count' && (conv.message_count || 0)}
                              {col.key === 'created_at' && formatDate(conv.created_at)}
                              {col.key === 'updated_at' && formatDate(conv.updated_at)}
                              {col.key === 'source' && (
                                <button
                                  className="source-button"
                                  onClick={() => handleShowSource(conv)}
                                  title="查看源码"
                                >
                                  {'</>'}
                                </button>
                              )}
                              {col.key === 'view' && (
                                <button
                                  className="view-button"
                                  onClick={() => handleViewConversationMessages(conv.id)}
                                  title="查看内容"
                                >
                                  查看内容
                                </button>
                              )}
                            </div>
                          ))}
                        </div>
                      ))
                    )}
                  </div>
                </div>
                </div>
                <div className="admin-pagination">
                  <span className="admin-pagination-info">
                    {conversationsTotal === 0
                      ? '暂无数据'
                      : `第 ${conversationsPageMeta.page} / ${conversationsPageMeta.totalPages} 页，共 ${conversationsTotal} 条`}
                  </span>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={conversationsPageMeta.page <= 1 || conversationsTotal === 0}
                    onClick={() => adminSetConvPage(conversationsPageMeta.page - 1)}
                  >
                    上一页
                  </button>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={
                      conversationsTotal === 0 ||
                      conversationsPageMeta.totalPages === 0 ||
                      conversationsPageMeta.page >= conversationsPageMeta.totalPages
                    }
                    onClick={() => adminSetConvPage(conversationsPageMeta.page + 1)}
                  >
                    下一页
                  </button>
                </div>
              </div>
            )}

            {activeTab === 'desktop' && (
              <div className="admin-desktop-releases">
                <p className="admin-release-android-hint">
                  与 <code>yarn build-and-upload</code> 一致：每次上传会提交整份 <code>src/changelog.json</code> 与整份 Core changelog，覆盖服务端记录；点击行末**文档图标**可弹窗查看**该版本**对应的说明摘要。
                </p>
                <div className="flex-table-container">
                  <div className="flex-table admin-desktop-releases-table">
                    <div className="flex-table-header">
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-version">版本</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">随包 Core</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">Windows</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">Mac</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-date">最近上传</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-changelog" title="构建时提交的说明">
                        说明
                      </div>
                    </div>
                    <div className="flex-table-body">
                      {desktopReleasesByVersion.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>暂无桌面端版本</div>
                        </div>
                      ) : (
                        desktopReleasesByVersion.map((row) => {
                          const dMeta = desktopRowBuildChangelogMeta(row);
                          return (
                            <div key={row.version} className="flex-table-row">
                              <div className="flex-table-cell admin-desktop-version-cell admin-desktop-col-version">{row.version}</div>
                              <div className="flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform">
                                {row.win32?.bundled_core_version || row.darwin?.bundled_core_version || "—"}
                              </div>
                              {!row.win32 ? (
                                <div className="flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform">—</div>
                              ) : (
                                <div className={`flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform ${row.win32.published ? 'is-published' : 'is-uploaded'}`}>
                                  <span className="admin-desktop-platform-status-text">{row.win32.published ? '已发布' : '已上传'}</span>
                                  <span className="admin-desktop-actions">
                                    {row.win32.cos_url && (
                                      <a href={row.win32.cos_url} target="_blank" rel="noopener noreferrer" className="admin-desktop-icon-btn" title="下载"><Download size={16} /></a>
                                    )}
                                    {row.win32.published ? (
                                      <button type="button" className="admin-desktop-icon-btn" onClick={() => setDesktopReleasePublished(row.win32.version, row.win32.platform, false)} title="取消发布"><X size={16} /></button>
                                    ) : (
                                      <button type="button" className="admin-desktop-icon-btn" onClick={() => setDesktopReleasePublished(row.win32.version, row.win32.platform, true)} title="发布"><Check size={16} /></button>
                                    )}
                                    <button type="button" className="admin-desktop-icon-btn admin-desktop-icon-btn-danger" onClick={() => setDesktopDeletePending({ version: row.win32.version, platform: row.win32.platform, platformLabel: 'Windows' })} title="删除"><Trash2 size={16} /></button>
                                  </span>
                                </div>
                              )}
                              {!row.darwin ? (
                                <div className="flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform">—</div>
                              ) : (
                                <div className={`flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform ${row.darwin.published ? 'is-published' : 'is-uploaded'}`}>
                                  <span className="admin-desktop-platform-status-text">{row.darwin.published ? '已发布' : '已上传'}</span>
                                  <span className="admin-desktop-actions">
                                    {row.darwin.cos_url && (
                                      <a href={row.darwin.cos_url} target="_blank" rel="noopener noreferrer" className="admin-desktop-icon-btn" title="下载"><Download size={16} /></a>
                                    )}
                                    {row.darwin.published ? (
                                      <button type="button" className="admin-desktop-icon-btn" onClick={() => setDesktopReleasePublished(row.darwin.version, row.darwin.platform, false)} title="取消发布"><X size={16} /></button>
                                    ) : (
                                      <button type="button" className="admin-desktop-icon-btn" onClick={() => setDesktopReleasePublished(row.darwin.version, row.darwin.platform, true)} title="发布"><Check size={16} /></button>
                                    )}
                                    <button type="button" className="admin-desktop-icon-btn admin-desktop-icon-btn-danger" onClick={() => setDesktopDeletePending({ version: row.darwin.version, platform: row.darwin.platform, platformLabel: 'Mac' })} title="删除"><Trash2 size={16} /></button>
                                  </span>
                                </div>
                              )}
                              <div className="flex-table-cell admin-desktop-col-date">{row.latestAt ? formatDate(row.latestAt) : '—'}</div>
                              <div className="flex-table-cell admin-desktop-col-changelog admin-desktop-changelog-icon-cell">
                                <button
                                  type="button"
                                  className="admin-desktop-icon-btn admin-changelog-icon-btn"
                                  onClick={() =>
                                    setReleaseChangelogModal({
                                      kind: 'desktop',
                                      title: `桌面 v${row.version} · 构建说明`,
                                      meta: dMeta,
                                    })
                                  }
                                  title={dMeta.hasAny ? `查看构建说明（${dMeta.totalCount} 条）` : '查看构建说明（暂无）'}
                                  aria-label="查看构建说明"
                                >
                                  <FileText size={18} />
                                </button>
                              </div>
                            </div>
                          );
                        })
                      )}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {activeTab === 'cli' && (
              <div className="admin-android-releases">
                <p className="settings-card-desc" style={{ marginBottom: '0.75rem' }}>
                  使用 FlopsDesktop 仓库执行 <code>yarn cli:build-upload</code>（Linux/macOS 会先生成 headless
                  tar.gz 再上传）。发布后用户可在设置页复制{' '}
                  <code>curl … | bash</code> 安装指令。仅 <code>.tar.gz</code> 支持在线安装脚本；<code>.zip</code>{' '}
                  请用户手动解压。每次上传提交整份 <code>python_cli/changelog.json</code> 与整份 Core changelog；点击**文档图标**弹窗查看**该 CLI 版本**的说明摘要。
                  已发布行点<strong>复制</strong>列可将完整命令写入剪贴板（悬停按钮可看全文；<code>tar.gz</code> 为安装脚本；<code>zip</code> 为下载命令）。
                </p>
                <div className="flex-table-container">
                  <div className="flex-table admin-desktop-releases-table admin-android-releases-table">
                    <div className="flex-table-header">
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-version">版本</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-filename">Core</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-filename">variant</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-filename">文件名</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-size">格式</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-size">大小</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-date">上传时间</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-changelog">说明</div>
                      <div className="flex-table-cell flex-table-header-cell admin-cli-col-install-cmd">复制</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">状态 / 操作</div>
                    </div>
                    <div className="flex-table-body">
                      {cliReleases.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                            暂无 CLI 包，请在本机运行{' '}
                            <code>yarn cli:build-upload</code>
                          </div>
                        </div>
                      ) : (
                        cliReleases.map((r) => {
                          const cMeta = cliRowBuildChangelogMeta(r);
                          const ext = String(r.archive_ext || '').toLowerCase();
                          const isTarGz = ext === 'tar.gz' || ext === 'tgz';
                          const installCmd =
                            r.published && cliInstallCommandBase
                              ? isTarGz
                                ? buildCliPinnedInstallCommand(cliInstallCommandBase, r.version, r.variant)
                                : buildCliDownloadCurlCommand(cliInstallCommandBase, r.filename)
                              : '';
                          const copyKey = `${r.version}-${r.variant}-install`;
                          return (
                            <div key={`${r.version}-${r.variant}`} className="flex-table-row">
                              <div className="flex-table-cell admin-desktop-version-cell admin-desktop-col-version">
                                {r.version}
                              </div>
                              <div className="flex-table-cell admin-android-col-filename">
                                {r.bundled_core_version || "—"}
                              </div>
                              <div className="flex-table-cell admin-android-col-filename">{r.variant}</div>
                              <div className="flex-table-cell admin-android-col-filename">{r.filename || '—'}</div>
                              <div className="flex-table-cell admin-android-col-size">{r.archive_ext || '—'}</div>
                              <div className="flex-table-cell admin-android-col-size">
                                {r.size != null
                                  ? r.size >= 1024 * 1024
                                    ? (r.size / (1024 * 1024)).toFixed(1) + ' MB'
                                    : (r.size / 1024).toFixed(1) + ' KB'
                                  : '—'}
                              </div>
                              <div className="flex-table-cell admin-desktop-col-date">
                                {r.uploaded_at ? formatDate(r.uploaded_at) : '—'}
                              </div>
                              <div className="flex-table-cell admin-desktop-col-changelog admin-desktop-changelog-icon-cell">
                                <button
                                  type="button"
                                  className="admin-desktop-icon-btn admin-changelog-icon-btn"
                                  onClick={() =>
                                    setReleaseChangelogModal({
                                      kind: 'cli',
                                      title: `CLI v${r.version} · ${r.variant} · 构建说明`,
                                      meta: cMeta,
                                    })
                                  }
                                  title={cMeta.hasAny ? `查看构建说明（${cMeta.totalCount} 条）` : '查看构建说明（暂无）'}
                                  aria-label="查看构建说明"
                                >
                                  <FileText size={18} />
                                </button>
                              </div>
                              <div className="flex-table-cell admin-cli-col-install-cmd">
                                {!r.published ? (
                                  <span className="admin-cli-install-placeholder">发布后可用</span>
                                ) : !installCmd ? (
                                  <span className="admin-cli-install-placeholder">缺少公开域名</span>
                                ) : (
                                  <div className="admin-cli-install-cmd-wrap">
                                    <button
                                      type="button"
                                      className="admin-desktop-icon-btn admin-cli-install-copy-btn"
                                      title={`${isTarGz ? '复制安装命令（Linux/macOS）' : '复制下载命令'}\n${installCmd}`}
                                      aria-label="复制安装或下载命令"
                                      onClick={() => copyCliInstallCommand(copyKey, installCmd)}
                                    >
                                      <Copy size={16} />
                                    </button>
                                    {cliInstallCmdCopyKey === copyKey ? (
                                      <span className="admin-cli-install-copied">已复制</span>
                                    ) : null}
                                  </div>
                                )}
                              </div>
                              <div
                                className={`flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform ${
                                  r.published ? 'is-published' : 'is-uploaded'
                                }`}
                              >
                                <span className="admin-desktop-platform-status-text">
                                  {r.published ? '已发布' : '已上传'}
                                </span>
                                <span className="admin-desktop-actions">
                                  {r.cos_url && (
                                    <a
                                      href={r.cos_url}
                                      target="_blank"
                                      rel="noopener noreferrer"
                                      className="admin-desktop-icon-btn"
                                      title="下载"
                                    >
                                      <Download size={16} />
                                    </a>
                                  )}
                                  {r.published ? (
                                    <button
                                      type="button"
                                      className="admin-desktop-icon-btn"
                                      onClick={() => setCliReleasePublished(r.version, r.variant, false)}
                                      title="取消发布"
                                    >
                                      <X size={16} />
                                    </button>
                                  ) : (
                                    <button
                                      type="button"
                                      className="admin-desktop-icon-btn"
                                      onClick={() => setCliReleasePublished(r.version, r.variant, true)}
                                      title="发布"
                                    >
                                      <Check size={16} />
                                    </button>
                                  )}
                                  <button
                                    type="button"
                                    className="admin-desktop-icon-btn admin-desktop-icon-btn-danger"
                                    onClick={() => setCliDeletePending({ version: r.version, variant: r.variant })}
                                    title="删除"
                                  >
                                    <Trash2 size={16} />
                                  </button>
                                </span>
                              </div>
                            </div>
                          );
                        })
                      )}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {activeTab === 'android' && (
              <div className="admin-android-releases">
                <p className="admin-release-android-hint">
                  Android 上传接口当前不接收 artifact / Core changelog；与桌面、CLI 的「构建时提交的说明」不同，此列表仅含包元数据。
                </p>
                <div className="flex-table-container">
                  <div className="flex-table admin-desktop-releases-table admin-android-releases-table">
                    <div className="flex-table-header">
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-version">版本</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-filename">APK 文件名</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-size">大小</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-date">上传时间</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">状态 / 操作</div>
                    </div>
                    <div className="flex-table-body">
                      {androidReleases.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>暂无 Android 版本，请使用 yarn build android upload 上传</div>
                        </div>
                      ) : (
                        androidReleases.map((r) => (
                          <div key={r.version} className="flex-table-row">
                            <div className="flex-table-cell admin-desktop-version-cell admin-desktop-col-version">{r.version}</div>
                            <div className="flex-table-cell admin-android-col-filename">{r.filename || '—'}</div>
                            <div className="flex-table-cell admin-android-col-size">
                              {r.size != null ? (r.size >= 1024 * 1024 ? (r.size / (1024 * 1024)).toFixed(1) + ' MB' : (r.size / 1024).toFixed(1) + ' KB') : '—'}
                            </div>
                            <div className="flex-table-cell admin-desktop-col-date">{r.uploaded_at || r.release_date ? formatDate(r.uploaded_at || r.release_date) : '—'}</div>
                            <div className={`flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform ${r.published ? 'is-published' : 'is-uploaded'}`}>
                              <span className="admin-desktop-platform-status-text">{r.published ? '已发布' : '已上传'}</span>
                              <span className="admin-desktop-actions">
                                {r.cos_url && (
                                  <a href={r.cos_url} target="_blank" rel="noopener noreferrer" className="admin-desktop-icon-btn" title="下载 APK"><Download size={16} /></a>
                                )}
                                {r.published ? (
                                  <button type="button" className="admin-desktop-icon-btn" onClick={() => setAndroidReleasePublished(r.version, false)} title="取消发布"><X size={16} /></button>
                                ) : (
                                  <button type="button" className="admin-desktop-icon-btn" onClick={() => setAndroidReleasePublished(r.version, true)} title="发布"><Check size={16} /></button>
                                )}
                                <button type="button" className="admin-desktop-icon-btn admin-desktop-icon-btn-danger" onClick={() => setAndroidDeletePending({ version: r.version })} title="删除"><Trash2 size={16} /></button>
                              </span>
                            </div>
                          </div>
                        ))
                      )}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {activeTab === 'messages' && (
              <div className="admin-table-panel admin-table-panel--compact">
                <div className="admin-table-panel-scroll flex-table-container--compact">
                  <div className="flex-table">
                  {/* 表头 */}
                  <div className="flex-table-header">
                    {messageColumns.map((col, index) => (
                      <div
                        key={col.key}
                        className={`flex-table-cell flex-table-header-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                        style={getSelectionTableCellStyle('messages', col, index)}
                      >
                        {col.key === 'checkbox' ? (
                          <input
                            type="checkbox"
                            checked={messages.length > 0 && messages.every(msg => selectedItems.messages.has(msg.id))}
                            onChange={(e) => handleSelectAll('messages', messages, e.target.checked)}
                            title="全选/取消全选"
                          />
                        ) : (
                          <span>{col.label}</span>
                        )}
                        {index < messageColumns.length - 1 && col.key !== 'checkbox' && (
                          <div
                            className="resizer"
                            onMouseDown={(e) => handleResizeStart(e, 'messages', index)}
                          />
                        )}
                      </div>
                    ))}
                  </div>
                  {/* 表体 */}
                  <div className="flex-table-body">
                    {messages.length === 0 ? (
                      <div className="flex-table-row empty-row">
                        <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                          暂无消息
                        </div>
                      </div>
                    ) : (
                      messages.map((msg) => (
                        <div key={msg.id} className="flex-table-row">
                          {messageColumns.map((col, index) => (
                            <div
                              key={col.key}
                              className={`flex-table-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                              style={getSelectionTableCellStyle('messages', col, index)}
                            >
                              {col.key === 'checkbox' && (
                                <input
                                  type="checkbox"
                                  checked={selectedItems.messages.has(msg.id)}
                                  onChange={(e) => handleItemSelect('messages', msg.id, e.target.checked)}
                                />
                              )}
                              {col.key === 'id' && <span className="conversation-id">{msg.id}</span>}
                              {col.key === 'conversation_id' && <span className="conversation-id">{msg.conversation_id}</span>}
                              {col.key === 'user_id' && msg.user_id}
                              {col.key === 'index' && msg.index}
                              {col.key === 'role' && msg.role}
                              {col.key === 'content' && (
                                <span title={msg.content}>
                                  {msg.content ? (msg.content.length > 50 ? msg.content.substring(0, 50) + '...' : msg.content) : '-'}
                                </span>
                              )}
                              {col.key === 'source' && (
                                <button
                                  className="source-button"
                                  onClick={() => handleShowSource(msg)}
                                  title="查看源码"
                                >
                                  {'</>'}
                                </button>
                              )}
                            </div>
                          ))}
                        </div>
                      ))
                    )}
                  </div>
                </div>
                </div>
                <div className="admin-pagination">
                  <span className="admin-pagination-info">
                    {messagesTotal === 0
                      ? '暂无数据'
                      : `第 ${messagesPageMeta.page} / ${messagesPageMeta.totalPages} 页，共 ${messagesTotal} 条`}
                  </span>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={messagesPageMeta.page <= 1 || messagesTotal === 0}
                    onClick={() => adminSetMsgPage(messagesPageMeta.page - 1)}
                  >
                    上一页
                  </button>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={
                      messagesTotal === 0 ||
                      messagesPageMeta.totalPages === 0 ||
                      messagesPageMeta.page >= messagesPageMeta.totalPages
                    }
                    onClick={() => adminSetMsgPage(messagesPageMeta.page + 1)}
                  >
                    下一页
                  </button>
                </div>
              </div>
            )}

            {activeTab === 'contextCompress' && (
              <div className="admin-table-panel admin-table-panel--compact">
                <p className="settings-card-desc" style={{ margin: '0 0 0.75rem' }}>
                  仅列出存在 <code>context_summaries</code> 归档或 <code>active_context_summary_id</code> 的对话。
                  点击「归档详情」可查看各版摘要正文与当前 active。
                </p>
                <div className="admin-table-panel-scroll flex-table-container--compact">
                  <div className="flex-table">
                    <div className="flex-table-header">
                      {contextCompressColumns.map((col, index) => (
                        <div
                          key={col.key}
                          className="flex-table-cell flex-table-header-cell"
                          style={getContextCompressCellStyle(index)}
                        >
                          <span>{col.label}</span>
                        </div>
                      ))}
                    </div>
                    <div className="flex-table-body">
                      {contextCompressItems.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                            暂无带压缩归档的对话（或当前页为空）
                          </div>
                        </div>
                      ) : (
                        contextCompressItems.map((row) => (
                          <div key={`${row.user_id}:${row.id}`} className="flex-table-row">
                            {contextCompressColumns.map((col, index) => (
                              <div
                                key={col.key}
                                className="flex-table-cell"
                                style={getContextCompressCellStyle(index)}
                              >
                                {col.key === 'id' && <span className="conversation-id">{row.id}</span>}
                                {col.key === 'user_id' && row.user_id}
                                {col.key === 'title' && (row.title || '新对话')}
                                {col.key === 'message_count' && (row.message_count ?? 0)}
                                {col.key === 'archive_count' && (row.archive_count ?? 0)}
                                {col.key === 'active_context_summary_id' && (
                                  <span className="conversation-id" title={row.active_context_summary_id || ''}>
                                    {row.active_context_summary_id || '—'}
                                  </span>
                                )}
                                {col.key === 'covers_exclusive_end' &&
                                  (row.covers_exclusive_end != null ? row.covers_exclusive_end : '—')}
                                {col.key === 'updated_at' &&
                                  (row.updated_at ? formatDate(row.updated_at) : '—')}
                                {col.key === 'detail' && (
                                  <button
                                    type="button"
                                    className="view-button"
                                    onClick={() => openContextCompressDetail(row)}
                                  >
                                    归档详情
                                  </button>
                                )}
                              </div>
                            ))}
                          </div>
                        ))
                      )}
                    </div>
                  </div>
                </div>
                <div className="admin-pagination">
                  <span className="admin-pagination-info">
                    {contextCompressTotal === 0
                      ? '暂无数据'
                      : `第 ${contextCompressPageMeta.page} / ${contextCompressPageMeta.totalPages} 页，共 ${contextCompressTotal} 条`}
                  </span>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={contextCompressPageMeta.page <= 1 || contextCompressTotal === 0}
                    onClick={() => adminSetCcPage(contextCompressPageMeta.page - 1)}
                  >
                    上一页
                  </button>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={
                      contextCompressTotal === 0 ||
                      contextCompressPageMeta.totalPages === 0 ||
                      contextCompressPageMeta.page >= contextCompressPageMeta.totalPages
                    }
                    onClick={() => adminSetCcPage(contextCompressPageMeta.page + 1)}
                  >
                    下一页
                  </button>
                </div>
              </div>
            )}
          </div>
        )}
      </div>
        </div>
      </div>

      {releaseChangelogModal && (
        <div className="modal-overlay" onClick={() => setReleaseChangelogModal(null)}>
          <div
            className="modal-content admin-release-changelog-modal"
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
            aria-labelledby="admin-release-changelog-title"
          >
            <div className="modal-header">
              <h2 id="admin-release-changelog-title">{releaseChangelogModal.title}</h2>
              <button
                type="button"
                className="modal-close-button"
                onClick={() => setReleaseChangelogModal(null)}
                aria-label="关闭"
              >
                ×
              </button>
            </div>
            <div className="modal-body admin-release-changelog-modal-body">
              <AdminReleaseChangelogModalBody
                kind={releaseChangelogModal.kind}
                meta={releaseChangelogModal.meta}
              />
            </div>
            <div className="modal-footer">
              <button
                type="button"
                className="modal-close-button-footer"
                onClick={() => setReleaseChangelogModal(null)}
              >
                关闭
              </button>
            </div>
          </div>
        </div>
      )}

      {/* JSON 源码弹窗 */}
      {desktopDeletePending && (
        <div className="modal-overlay" onClick={() => setDesktopDeletePending(null)}>
          <div className="modal-content admin-desktop-delete-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>确认删除</h2>
              <button type="button" className="modal-close-button" onClick={() => setDesktopDeletePending(null)}>×</button>
            </div>
            <div className="modal-body">
              <p>确定删除 <strong>{desktopDeletePending.version}</strong>（{desktopDeletePending.platformLabel}）的安装包记录？删除后需重新上传该包才能再次发布。</p>
            </div>
            <div className="modal-footer">
              <button type="button" className="modal-close-button-footer" onClick={() => setDesktopDeletePending(null)}>取消</button>
              <button type="button" className="admin-desktop-delete-confirm-btn" onClick={() => deleteDesktopRelease(desktopDeletePending.version, desktopDeletePending.platform)}>确定删除</button>
            </div>
          </div>
        </div>
      )}

      {cliDeletePending && (
        <div className="modal-overlay" onClick={() => setCliDeletePending(null)}>
          <div className="modal-content admin-desktop-delete-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>确认删除</h2>
              <button type="button" className="modal-close-button" onClick={() => setCliDeletePending(null)}>
                ×
              </button>
            </div>
            <div className="modal-body">
              <p>
                确定删除 CLI 包 <strong>{cliDeletePending.version}</strong>（{cliDeletePending.variant}
                ）的记录？删除后需重新上传该包才能再次发布。
              </p>
            </div>
            <div className="modal-footer">
              <button type="button" className="modal-close-button-footer" onClick={() => setCliDeletePending(null)}>
                取消
              </button>
              <button
                type="button"
                className="admin-desktop-delete-confirm-btn"
                onClick={() => deleteCliRelease(cliDeletePending.version, cliDeletePending.variant)}
              >
                确定删除
              </button>
            </div>
          </div>
        </div>
      )}

      {androidDeletePending && (
        <div className="modal-overlay" onClick={() => setAndroidDeletePending(null)}>
          <div className="modal-content admin-desktop-delete-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>确认删除</h2>
              <button type="button" className="modal-close-button" onClick={() => setAndroidDeletePending(null)}>×</button>
            </div>
            <div className="modal-body">
              <p>确定删除 Android 版本 <strong>{androidDeletePending.version}</strong> 的记录？删除后需重新上传 APK 才能再次发布。</p>
            </div>
            <div className="modal-footer">
              <button type="button" className="modal-close-button-footer" onClick={() => setAndroidDeletePending(null)}>取消</button>
              <button type="button" className="admin-desktop-delete-confirm-btn" onClick={() => deleteAndroidRelease(androidDeletePending.version)}>确定删除</button>
            </div>
          </div>
        </div>
      )}

      {ccDetail.open && (
        <div className="modal-overlay" onClick={closeContextCompressDetail}>
          <div
            className="modal-content admin-cc-detail-modal"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="modal-header">
              <h2>上下文压缩归档</h2>
              <button
                type="button"
                className="modal-close-button"
                onClick={closeContextCompressDetail}
              >
                ×
              </button>
            </div>
            <div className="modal-body">
              {ccDetail.loading && <p>加载中…</p>}
              {ccDetail.error && !ccDetail.loading && (
                <p className="admin-cc-detail-error">{ccDetail.error}</p>
              )}
              {ccDetail.data && !ccDetail.loading && (
                <>
                  <p className="settings-card-desc" style={{ marginBottom: '0.75rem' }}>
                    对话 <code>{ccDetail.data.conversation_id}</code> · 用户{' '}
                    <code>{ccDetail.data.user_id}</code>
                    {ccDetail.data.title ? ` · ${ccDetail.data.title}` : ''}
                    <br />
                    服务端压缩开关（config）：{' '}
                    <strong>{ccDetail.data.compress_enabled_runtime ? '已启用' : '未启用'}</strong>
                    {' · '}
                    当前 active ID：{' '}
                    <code>{ccDetail.data.active_context_summary_id || '—'}</code>
                  </p>
                  {(ccDetail.data.context_summaries || []).length === 0 ? (
                    <p>无归档条目（仅可能存在孤立的 active 指针）。</p>
                  ) : (
                    (ccDetail.data.context_summaries || []).map((s, i) => {
                      const isActive = ccDetail.data.active_context_summary_id === s?.id;
                      return (
                        <div
                          key={s?.id || i}
                          className={`admin-cc-detail-summary${isActive ? ' is-active' : ''}`}
                        >
                          <div className="admin-cc-detail-summary-meta">
                            <strong>{s?.id || '(无 id)'}</strong>
                            {isActive && <span className="admin-cc-detail-badge">当前 active</span>}
                            <span className="admin-cc-detail-meta-bits">
                              {s?.created_at ? `创建 ${formatDate(s.created_at)}` : ''}
                              {s?.covers_exclusive_end != null
                                ? ` · 覆盖至下标 ${s.covers_exclusive_end}`
                                : ''}
                              {s?.supersedes ? ` · 接替 ${s.supersedes}` : ''}
                            </span>
                          </div>
                          <pre className="admin-cc-detail-summary-text">
                            {(s?.summary_text || '').trim() || '（无正文）'}
                          </pre>
                        </div>
                      );
                    })
                  )}
                </>
              )}
            </div>
            <div className="modal-footer">
              <button
                type="button"
                className="modal-close-button-footer"
                onClick={closeContextCompressDetail}
              >
                关闭
              </button>
            </div>
          </div>
        </div>
      )}

      {createUserModalOpen && (
        <div className="modal-overlay" onClick={closeCreateUserModal}>
          <div className="modal-content admin-create-user-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>创建新用户</h2>
              <button type="button" className="modal-close-button" onClick={closeCreateUserModal} aria-label="关闭">
                ×
              </button>
            </div>
            <form className="modal-body admin-create-user-form" onSubmit={handleCreateUserSubmit}>
              <label className="admin-create-user-label">
                用户 ID <span className="admin-create-user-required">*</span>
                <input
                  type="text"
                  className="admin-create-user-input"
                  value={createUserForm.id}
                  onChange={(ev) => setCreateUserForm((f) => ({ ...f, id: ev.target.value }))}
                  disabled={createUserSubmitting}
                  autoComplete="username"
                  placeholder="登录用，不可含冒号"
                />
              </label>
              <label className="admin-create-user-label">
                密码 <span className="admin-create-user-required">*</span>
                <input
                  type="password"
                  className="admin-create-user-input"
                  value={createUserForm.password}
                  onChange={(ev) => setCreateUserForm((f) => ({ ...f, password: ev.target.value }))}
                  disabled={createUserSubmitting}
                  autoComplete="new-password"
                />
              </label>
              <label className="admin-create-user-label">
                昵称（可选）
                <input
                  type="text"
                  className="admin-create-user-input"
                  value={createUserForm.nickname}
                  onChange={(ev) => setCreateUserForm((f) => ({ ...f, nickname: ev.target.value }))}
                  disabled={createUserSubmitting}
                  placeholder="留空则与用户 ID 相同"
                />
              </label>
              {createUserError ? (
                <div className="admin-create-user-error" role="alert">
                  {createUserError}
                </div>
              ) : null}
              <div className="modal-footer admin-create-user-footer">
                <button
                  type="button"
                  className="modal-close-button-footer"
                  onClick={closeCreateUserModal}
                  disabled={createUserSubmitting}
                >
                  取消
                </button>
                <button type="submit" className="admin-create-user-submit" disabled={createUserSubmitting}>
                  {createUserSubmitting ? '创建中…' : '创建'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      <EditProfileModal
        open={!!profileEditUser}
        onClose={() => setProfileEditUser(null)}
        user={profileEditUser}
        title="编辑用户资料"
        onSaved={async () => {
          await refreshAdminUsersList();
          if (profileEditUser && user && profileEditUser.id === user.id) {
            await checkAuth();
          }
        }}
      />

      {modalOpen && (
        <div className="modal-overlay" onClick={handleCloseModal}>
          <div className="modal-content" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>源码</h2>
              <button className="modal-close-button" onClick={handleCloseModal}>
                ×
              </button>
            </div>
            <div className="modal-body">
              <pre className="modal-json-content">{modalContent}</pre>
            </div>
            <div className="modal-footer">
              <button className="modal-copy-button" onClick={() => {
                navigator.clipboard.writeText(modalContent);
                alert('已复制到剪贴板');
              }}>
                复制
              </button>
              <button className="modal-close-button-footer" onClick={handleCloseModal}>
                关闭
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}


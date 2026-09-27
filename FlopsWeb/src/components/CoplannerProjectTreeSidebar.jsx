import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ChevronRight, Clock, Folder, ListTodo, Plus, X } from 'lucide-react';
import { fetchUserProjects, taskApi } from '../flowtaskCoreInit.js';
import { ContextMenu } from '../flowtask-core';

/** lastediteddatetime（ISO 字符串或时间戳）→ 中文相对时间（如"3 天前"）。无法解析返回空串。 */
function formatRelativeTime(raw) {
  if (raw == null || raw === '') return '';
  let ms;
  if (typeof raw === 'number') {
    ms = raw < 1e12 ? raw * 1000 : raw; // 秒 vs 毫秒启发式
  } else {
    const parsed = Date.parse(String(raw));
    if (Number.isNaN(parsed)) return '';
    ms = parsed;
  }
  let diff = Date.now() - ms;
  if (diff < 0) diff = 0;
  const min = Math.floor(diff / 60000);
  if (min < 1) return '刚刚';
  if (min < 60) return `${min} 分钟前`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `${hr} 小时前`;
  const day = Math.floor(hr / 24);
  if (day < 30) return `${day} 天前`;
  const mon = Math.floor(day / 30);
  if (mon < 12) return `${mon} 个月前`;
  return `${Math.floor(day / 365)} 年前`;
}

/**
 * 项目任务数缓存（模块级，跨对话/重开选择器复用）：pid → count。
 * /api/flowtask/projects 不含任务数（仅 conversation_count），需单独拉 /tasks 数图节点。
 * 缓存不失效——选择器里任务数只作近似摘要，可容忍轻微过时。
 */
const projectTaskCountCache = new Map();

/** 卡片挂载时懒取任务数（缓存命中即同步返回）；返回 null 表示尚在加载/无数据。 */
function useProjectTaskCount(projectId) {
  const pid = String(projectId || '');
  const [count, setCount] = useState(() =>
    projectTaskCountCache.has(pid) ? projectTaskCountCache.get(pid) : null,
  );
  useEffect(() => {
    if (!pid) return undefined;
    if (projectTaskCountCache.has(pid)) {
      setCount(projectTaskCountCache.get(pid));
      return undefined;
    }
    let cancelled = false;
    // 图节点含区域/里程碑等结构节点，list.length 作近似任务数（选择器摘要够用）
    taskApi.fetchTasks({ projectId: pid }, (list) => {
      if (cancelled) return;
      const n = Array.isArray(list) ? list.length : 0;
      projectTaskCountCache.set(pid, n);
      setCount(n);
    });
    return () => {
      cancelled = true;
    };
  }, [pid]);
  return count;
}

/** dialog 选择器里的项目卡片：名称 + 描述（截断）+ 任务数 / 最近编辑时间。 */
function ProjectCard({ project, active, onPick }) {
  const name = project.name || '(未命名)';
  const desc = String(project.description || '').trim();
  const updatedLabel = formatRelativeTime(project.lastediteddatetime);
  const taskCount = useProjectTaskCount(project.id);
  const hasMeta = taskCount != null || !!updatedLabel;
  return (
    <li>
      <button
        type="button"
        className={`coplanner-project-card${active ? ' coplanner-project-card--active' : ''}`}
        onClick={() => onPick(project)}
        title={name}
        aria-current={active ? 'true' : undefined}
      >
        <div className="coplanner-project-card-top">
          <span className="coplanner-project-card-name">{name}</span>
          {desc ? <span className="coplanner-project-card-desc">{desc}</span> : null}
        </div>
        {hasMeta ? (
          <div className="coplanner-project-card-meta">
            {taskCount != null ? (
              <span className="coplanner-project-card-meta-item">
                <ListTodo size={12} strokeWidth={2} aria-hidden />
                {taskCount} 个任务
              </span>
            ) : null}
            {updatedLabel ? (
              <span className="coplanner-project-card-meta-item">
                <Clock size={12} strokeWidth={2} aria-hidden />
                {updatedLabel}
              </span>
            ) : null}
          </div>
        ) : null}
      </button>
    </li>
  );
}

/**
 * Coplanner 项目列表侧栏（对标 FlowTask 独立站 LeftSidebar 的活跃/归档两段）。
 * 复用 Cowriter 文档树侧栏的外壳类名（.cowriter-flowdoc-tree-panel*）。两种呈现：
 *   - wide-tree（默认，overlay=false）：外置常驻侧栏，透明底 / 无边框 / 常开。
 *   - 内联叠层（overlay=true，即传入 onClose）：窄屏下由目录图标开合的滑动面板，
 *     自带 backdrop + 关闭按钮，随 open 平移进出（对标 CowriterFlowDocTreeSidebar）。
 *
 * 数据自取（与 CoplannerPane 选择器、index 项目胶囊同源 /api/flowtask/projects），
 * 避免把 projects 一路穿过 Chat；也接受 projects prop 覆盖（若父级已有）。
 *
 * @param {Array<{id:any,name?:string,archived?:boolean}>} [props.projects] 可选：外部已有的项目列表（传入即不自取）
 * @param {string|null} props.selectedProjectId 当前选中项目 id
 * @param {Array<string>} [props.openProjectIds] 当前已打开的项目 id 列表（多开场景，非 active 的已开项目标次级标记）
 * @param {(pid: string, proj: object) => void} props.onSelectProject 选中项目回调
 * @param {React.ReactNode} [props.headerSlot] 头部槽（wide-tree 下渲染模式切换器）
 * @param {boolean} [props.open] 内联叠层是否展开（仅 overlay 模式生效）
 * @param {() => void} [props.onClose] 关闭回调；传入即启用内联叠层模式（backdrop + 关闭按钮 + 滑动）
 * @param {string} [props.panelId] 面板 id（供目录图标 aria-controls 指向）
 * @param {'drawer'|'dialog'} [props.presentation] overlay 呈现：drawer（默认，侧滑）/ dialog（居中模态，如输入区选项目）
 */
export default function CoplannerProjectTreeSidebar({
  projects: projectsProp = null,
  selectedProjectId = null,
  openProjectIds = null,
  onSelectProject,
  headerSlot = null,
  open = true,
  onClose = null,
  panelId = null,
  presentation = 'drawer',
  onCreateProject = null,
  onOpenProject = null,
  onEditProject = null,
  onDeleteProject = null,
  onArchiveProject = null,
  onUnarchiveProject = null,
}) {
  const overlay = typeof onClose === 'function';
  const isDialog = overlay && presentation === 'dialog';
  const controlled = Array.isArray(projectsProp);
  const [projects, setProjects] = useState(() => (controlled ? projectsProp : []));
  const [loading, setLoading] = useState(!controlled);
  const [error, setError] = useState(null);
  const [showArchived, setShowArchived] = useState(false);
  const listRef = useRef(null);
  const openIdSet = useMemo(
    () => new Set((Array.isArray(openProjectIds) ? openProjectIds : []).map((x) => String(x))),
    [openProjectIds],
  );

  // 项目右键菜单（对标 FlowTask 独立站 LeftSidebar）：项目项上 → 打开/编辑/归档/删除；
  // 空白处 → 新建项目。两者分开判定启用——ContextMenu 的项目分支一次性渲染全部四个操作按钮，
  // 若仅 onCreateProject 而无任一项目操作回调，项目行右键会弹出一堆点了没反应的死按钮，
  // 故项目行右键要求至少有一个操作回调；空白处右键只看 onCreateProject。
  const [ctxMenu, setCtxMenu] = useState({ visible: false, x: 0, y: 0, project: null });
  const itemMenuEnabled =
    !isDialog && !!(onOpenProject || onEditProject || onDeleteProject || onArchiveProject || onUnarchiveProject);
  const paneMenuEnabled = !isDialog && !!onCreateProject;

  const openItemMenu = useCallback(
    (e, proj) => {
      if (!itemMenuEnabled) return;
      e.preventDefault();
      e.stopPropagation();
      setCtxMenu({ visible: true, x: e.clientX, y: e.clientY, project: proj || null });
    },
    [itemMenuEnabled],
  );

  const openPaneMenu = useCallback(
    (e) => {
      if (!paneMenuEnabled) return;
      e.preventDefault();
      setCtxMenu({ visible: true, x: e.clientX, y: e.clientY, project: null });
    },
    [paneMenuEnabled],
  );

  const closeMenu = useCallback(() => setCtxMenu((s) => ({ ...s, visible: false })), []);

  const handleMenuAction = useCallback(
    (action) => {
      const proj = ctxMenu.project;
      closeMenu();
      if (action === 'create') onCreateProject?.();
      else if (action === 'open' && proj) onOpenProject?.(proj);
      else if (action === 'edit' && proj) onEditProject?.(proj);
      else if (action === 'delete' && proj) onDeleteProject?.(proj);
      else if (action === 'archive' && proj) onArchiveProject?.(proj);
      else if (action === 'unarchive' && proj) onUnarchiveProject?.(proj);
    },
    [ctxMenu.project, closeMenu, onCreateProject, onOpenProject, onEditProject, onDeleteProject, onArchiveProject, onUnarchiveProject],
  );

  const [reloadKey, setReloadKey] = useState(0);
  useEffect(() => {
    if (controlled) {
      setProjects(projectsProp);
      setLoading(false);
      return undefined;
    }
    let cancelled = false;
    setError(null);
    (async () => {
      try {
        const list = await fetchUserProjects();
        if (cancelled) return;
        setProjects(Array.isArray(list) ? list : []);
      } catch (e) {
        if (!cancelled) setError(e?.message || String(e));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [controlled, projectsProp, reloadKey]);

  // 新建/编辑/归档/删除项目等外部动作统一广播 flowtask-projects-changed（见 ConversationList.jsx），
  // 自取模式下监听它触发重拉，保持与宿主其它项目视图（会话列表侧栏等）同步。
  useEffect(() => {
    if (controlled) return undefined;
    const onChanged = () => setReloadKey((k) => k + 1);
    window.addEventListener('flowtask-projects-changed', onChanged);
    return () => window.removeEventListener('flowtask-projects-changed', onChanged);
  }, [controlled]);

  const { activeProjects, archivedProjects } = useMemo(() => {
    const byName = (a, b) =>
      String(a?.name || '').localeCompare(String(b?.name || ''), 'zh-Hans-CN');
    const active = [];
    const archived = [];
    for (const p of Array.isArray(projects) ? projects : []) {
      if (p?.archived) archived.push(p);
      else active.push(p);
    }
    active.sort(byName);
    archived.sort(byName);
    return { activeProjects: active, archivedProjects: archived };
  }, [projects]);

  const handlePick = useCallback(
    (proj) => {
      const pid = proj?.id != null ? String(proj.id) : '';
      if (pid) onSelectProject?.(pid, proj);
    },
    [onSelectProject],
  );

  const renderItem = (p) => {
    const pid = String(p.id);
    const active = selectedProjectId != null && String(selectedProjectId) === pid;
    // dialog 选择器：富卡片（名称/描述/任务数/最近编辑）；抽屉 / wide-tree：保留紧凑行。
    if (isDialog) {
      return <ProjectCard key={pid} project={p} active={active} onPick={handlePick} />;
    }
    const name = p.name || '(未命名)';
    // active 项目按不变量必然在 openProjectIds 里（父级选中即加入 open 集合），
    // 「已打开」标签不再排除 active——当前选中的项目也一并显示。
    const isOpen = openIdSet.has(pid);
    return (
      <li key={pid}>
        <button
          type="button"
          className={`coplanner-tree-item${active ? ' coplanner-tree-item--active' : ''}${
            isOpen ? ' coplanner-tree-item--open' : ''
          }`}
          onClick={() => handlePick(p)}
          onContextMenu={itemMenuEnabled ? (e) => openItemMenu(e, p) : undefined}
          title={isOpen ? `${name}（已打开）` : name}
          aria-current={active ? 'true' : undefined}
        >
          <Folder size={14} strokeWidth={2} aria-hidden className="coplanner-tree-item-icon" />
          <span className="coplanner-tree-item-name">{name}</span>
          {isOpen ? <span className="coplanner-tree-item-open-label">已打开</span> : null}
        </button>
      </li>
    );
  };

  // overlay 模式随 open 开合；wide-tree 常驻恒 --open。
  const panelOpen = overlay ? open : true;
  const headerTitle = onSelectProject ? '选择项目' : '项目目录';

  const tree = (
    <>
      {overlay ? (
        <div
          className={`cowriter-flowdoc-tree-backdrop${
            panelOpen ? ' cowriter-flowdoc-tree-backdrop--visible' : ''
          }${overlay ? ' cowriter-flowdoc-tree-backdrop--fixed' : ''}`}
          aria-hidden={!panelOpen}
          onClick={onClose}
        />
      ) : null}
      <div
        id={panelId || undefined}
        className={`cowriter-flowdoc-tree-panel${panelOpen ? ' cowriter-flowdoc-tree-panel--open' : ''}${
          isDialog ? ' cowriter-flowdoc-tree-panel--dialog' : ''
        }`}
        role={overlay ? 'dialog' : 'region'}
        aria-modal={overlay ? (isDialog ? 'true' : 'false') : undefined}
        aria-label={headerTitle}
        aria-hidden={overlay ? !panelOpen : undefined}
      >
        <div className="cowriter-flowdoc-tree-panel-header">
          {headerSlot ? (
            <div className="cowriter-flowdoc-tree-panel-header-slot">{headerSlot}</div>
          ) : (
            <span className="cowriter-flowdoc-tree-panel-title">{headerTitle}</span>
          )}
          {(!isDialog && onCreateProject) || overlay ? (
            <div className="coplanner-tree-panel-header-actions">
              {!isDialog && onCreateProject ? (
                <button
                  type="button"
                  className="coplanner-tree-panel-create-btn"
                  onClick={() => onCreateProject()}
                  aria-label="新建项目"
                  title="新建项目"
                >
                  <Plus size={16} strokeWidth={2} aria-hidden />
                </button>
              ) : null}
              {overlay ? (
                <button
                  type="button"
                  className="cowriter-flowdoc-tree-panel-close"
                  onClick={onClose}
                  aria-label="关闭项目目录"
                  title="关闭"
                >
                  <X size={16} strokeWidth={2} aria-hidden />
                </button>
              ) : null}
            </div>
          ) : null}
        </div>
        <div className="cowriter-flowdoc-tree-panel-body">
          {error ? (
            <p className="cowriter-flowdoc-tree-error">{error}</p>
          ) : loading && !projects.length ? (
            <p className="cowriter-flowdoc-tree-hint">加载中…</p>
          ) : !activeProjects.length && !archivedProjects.length ? (
            <p className="cowriter-flowdoc-tree-hint">暂无项目</p>
          ) : (
            <div
              className="coplanner-tree-list"
              ref={listRef}
              onContextMenu={paneMenuEnabled ? openPaneMenu : undefined}
            >
              {activeProjects.length ? (
                <ul className="coplanner-tree-group">{activeProjects.map(renderItem)}</ul>
              ) : (
                <p className="cowriter-flowdoc-tree-hint">暂无活跃项目</p>
              )}
              {archivedProjects.length ? (
                <div className="coplanner-tree-archived">
                  <button
                    type="button"
                    className={`coplanner-tree-archived-toggle${
                      showArchived ? ' coplanner-tree-archived-toggle--open' : ''
                    }`}
                    aria-expanded={showArchived}
                    onClick={() => setShowArchived((v) => !v)}
                  >
                    <ChevronRight
                      className="coplanner-tree-archived-chevron"
                      size={14}
                      strokeWidth={2}
                      aria-hidden
                    />
                    <span className="coplanner-tree-archived-label">已归档</span>
                    <span className="coplanner-tree-archived-count">{archivedProjects.length}</span>
                  </button>
                  {showArchived ? (
                    <ul className="coplanner-tree-group coplanner-tree-group--archived">
                      {archivedProjects.map(renderItem)}
                    </ul>
                  ) : null}
                </div>
              ) : null}
            </div>
          )}
        </div>
      </div>
      {ctxMenu.visible ? (
        <div className="ftc-root">
          <ContextMenu
            pos={{ x: ctxMenu.x, y: ctxMenu.y }}
            visible={ctxMenu.visible}
            project={ctxMenu.project}
            onAction={handleMenuAction}
            onClose={closeMenu}
          />
        </div>
      ) : null}
    </>
  );

  // dialog（居中模态）/ drawer（侧滑抽屉）都用 position:fixed 铺满视口。若 DOM 上游存在
  // transform / filter / contain 等会新建"containing block"的祖先，fixed 会退化为相对该祖先
  // 定位 + 被其 overflow 裁掉 → 弹窗/抽屉整块跑到屏外/被切没（看似空白），或被限制在宿主
  // pane 范围内贴不到窗口真实左缘（全宽模式下 pane 左边还有对话标签栏等兄弟栏目时会这样）。
  // 挂到 document.body 让 fixed 恒相对视口，免疫任何祖先 CSS。
  if (overlay && typeof document !== 'undefined') {
    return createPortal(tree, document.body);
  }
  return tree;
}

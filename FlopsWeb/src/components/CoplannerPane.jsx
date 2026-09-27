import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { X, Folder, ListTree } from 'lucide-react';
import CoplannerProjectTreeSidebar from './CoplannerProjectTreeSidebar.jsx';
import LeftPaneModeMenu from './LeftPaneModeMenu.jsx';
import FlowtaskProjectGraphPanel from './FlowtaskProjectGraphPanel.jsx';
import { fetchUserProjects } from '../flowtaskCoreInit.js';

const COPLANNER_TREE_PANEL_ID = 'coplanner-project-tree-panel';

/**
 * 拉取用户项目列表（与项目侧栏 / 选择器同源 /api/flowtask/projects）。
 * CoplannerPane 用它解析顶部 tab 的项目名称，并把结果透传给选择器（避免重复请求）。
 */
function useUserProjects() {
  const [projects, setProjects] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [reloadKey, setReloadKey] = useState(0);
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    (async () => {
      try {
        const list = await fetchUserProjects();
        if (!cancelled) setProjects(Array.isArray(list) ? list : []);
      } catch (e) {
        if (!cancelled) setError(e?.message || String(e));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [reloadKey]);
  // 新建/归档/删除项目等操作统一广播 flowtask-projects-changed（见 ConversationList.jsx /
  // CoplannerProjectTreeSidebar.jsx 自取模式）；顶部 tab 的 nameById 也来自本 hook，
  // 若不跟着重拉，刚创建的项目在 tab 上会因为查不到名字而 fallback 显示裸 id。
  useEffect(() => {
    const onChanged = () => setReloadKey((k) => k + 1);
    window.addEventListener('flowtask-projects-changed', onChanged);
    return () => window.removeEventListener('flowtask-projects-changed', onChanged);
  }, []);
  return { projects, loading, error };
}

/** 与 CowriterDocTabSegment 同款：灰色轨道 + 选中项白色浮片；多项目时可关单页。 */
function CoplannerProjectTab({ pid, name, isActive, onSelect, onCloseTab, allowClose }) {
  const label = name || pid || '—';
  return (
    <div
      className={`cowriter-doc-tab-segment${isActive ? ' cowriter-doc-tab-segment--active' : ''}`}
      role="none"
    >
      <button
        type="button"
        className="cowriter-doc-tab-segment-main"
        role="tab"
        aria-selected={isActive}
        id={`coplanner-tab-${pid}`}
        onClick={() => onSelect(pid)}
        title={label}
      >
        <span className="cowriter-doc-tab-segment-label">{label}</span>
      </button>
      {allowClose ? (
        <button
          type="button"
          className="cowriter-doc-tab-segment-dismiss"
          aria-label={`关闭项目 ${label}`}
          title="关闭此项目"
          onClick={(e) => {
            e.stopPropagation();
            onCloseTab(pid);
          }}
        >
          <X className="cowriter-doc-tab-segment-dismiss-icon" size={10} strokeWidth={2} aria-hidden />
        </button>
      ) : null}
    </div>
  );
}

/**
 * Coplanner 左侧工作区（FlowTask 项目画布）——支持多项目 tab（对标 CowriterDocPane 的文档 tab）。
 * - 顶部 floating bar 渲染所有已打开项目的 tab（≥1 时，单项目也显示，区别于文档 tab），
 *   点击切换 activeProjectId，X 关单项目。
 * - 已选中项目：挂 FlowtaskProjectGraphPanel（ReactFlow 画布 + 协作），满屏 full-bleed；切 tab 按
 *   activeProjectId remount（从服务端重载，避免隐藏画布的 ReactFlow 尺寸/多路协作连接问题）。
 * - 未打开任何项目：展示项目选择器（同源 /api/flowtask/projects），选中后经 onSelectProject 上抛，
 *   由父级加入 openProjectIds 并设为 active。
 * 复用 Cowriter 的分屏外壳（.cowriter-doc-pane + floating bar），保证左右分屏几何一致。
 */
export default function CoplannerPane({
  layoutMode,
  onSelectLayoutMode,
  onClosePane,
  openProjectIds = [],
  activeProjectId = null,
  userId = '',
  onSelectProject,
  onCloseProject,
  onCreateProject = null,
  hideModeSwitcher = false,
  isActive = true,
  /** string[]：只显示「当前有打开项」的 mode，透传给 SidebarModeSwitcher */
  activeLayoutModes = undefined,
  /** Coplanner 聚焦请求 {requestId,taskId,projectId}：点任务工具卡标题时下发，透传给图面板。 */
  focusTaskRequest = null,
  /** 聚焦结果回调 onFocusResult(taskId, success)：透传给图面板→FlowChart，供来源卡飘 toast。 */
  onFocusResult = null,
  /** 任务引用回调 onInsertTaskRef({taskId,projectId,title,mode})：引用落到 composer（非直接给 AI）。
   *  本组件据此拼出 flowtask-core 通用的 nodeContextMenuExtras 注入节点右键菜单（submodule 不认业务语义）。 */
  onInsertTaskRef = null,
}) {
  const ids = useMemo(
    () => (Array.isArray(openProjectIds) ? openProjectIds.map((x) => String(x)) : []),
    [openProjectIds],
  );
  const activeId = activeProjectId != null ? String(activeProjectId) : null;
  const hasActiveProject = activeId != null && ids.includes(activeId);

  // 节点右键菜单额外项：宿主提供业务标签「引用到对话 / 引用任务及子树到对话」+ 回调，注入 flowtask-core
  // 的通用 ContextMenu（submodule 不认业务语义，仅遍历渲染）。引用落 composer，非直接给 AI。
  // projectId 用 activeId：画布即该项目、节点均属之，而 onClick(nodeId,nodeData) 签名不带 projectId。
  const nodeContextMenuExtras = useMemo(() => {
    if (typeof onInsertTaskRef !== 'function' || !activeId) return [];
    return [
      {
        key: 'insert_task_ref',
        label: '引用到对话',
        onClick: (nodeId, nodeData) =>
          onInsertTaskRef({ taskId: nodeId, projectId: activeId, title: nodeData?.title, mode: 'task' }),
      },
      {
        key: 'insert_task_ref_subtree',
        label: '引用任务及子树到对话',
        onClick: (nodeId, nodeData) =>
          onInsertTaskRef({ taskId: nodeId, projectId: activeId, title: nodeData?.title, mode: 'subtree' }),
      },
    ];
  }, [onInsertTaskRef, activeId]);

  const { projects, loading, error } = useUserProjects();
  const nameById = useMemo(() => {
    const m = {};
    for (const p of Array.isArray(projects) ? projects : []) {
      if (p?.id != null) m[String(p.id)] = p.name || '(未命名)';
    }
    return m;
  }, [projects]);

  // 窄屏（无 wide-tree 侧栏）下由目录图标开合的内联项目树叠层。wide-tree 时外置侧栏常驻，
  // 此处目录图标整体隐藏，叠层也不渲染，避免两处项目树并存。
  const [treeOpen, setTreeOpen] = useState(false);
  const showInlineTree = !hideModeSwitcher;
  useEffect(() => {
    if (hideModeSwitcher && treeOpen) setTreeOpen(false);
  }, [hideModeSwitcher, treeOpen]);

  const handleTreeSelectProject = useCallback(
    (pid, proj) => {
      onSelectProject?.(pid, proj);
      setTreeOpen(false);
    },
    [onSelectProject],
  );

  const handleSelectTab = useCallback(
    (pid) => {
      onSelectProject?.(String(pid), nameById[String(pid)] ? { id: pid, name: nameById[String(pid)] } : null);
    },
    [onSelectProject, nameById],
  );

  const handleCloseTab = useCallback(
    (pid) => {
      onCloseProject?.(String(pid));
    },
    [onCloseProject],
  );

  // 长宽比自适应：coplanner 画布区宽高比 < 1:1 时，任务详情从右侧栏改挂底部面板。
  // 观察承载图面板的 host（尺寸只随外层分栏变化，不随详情面板增删——无反馈回路），
  // rAF 防抖 + 滞回带（1.0↘进 bottom / 1.05↗退回 sidebar）避免临界抖动。
  const graphHostRef = useRef(null);
  const [graphLayout, setGraphLayout] = useState('sidebar');
  useEffect(() => {
    const el = graphHostRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return undefined;
    let raf = 0;
    const evaluate = () => {
      const w = el.clientWidth;
      const h = el.clientHeight;
      if (!w || !h) return;
      setGraphLayout((prev) =>
        prev === 'bottom' ? (w > 1.05 * h ? 'sidebar' : 'bottom') : (w < 1.0 * h ? 'bottom' : 'sidebar'),
      );
    };
    const onResize = () => {
      if (raf) cancelAnimationFrame(raf);
      raf = requestAnimationFrame(evaluate);
    };
    const ro = new ResizeObserver(onResize);
    ro.observe(el);
    evaluate();
    return () => {
      if (raf) cancelAnimationFrame(raf);
      ro.disconnect();
    };
  }, [hasActiveProject, isActive]);

  return (
    <aside
      className={`cowriter-doc-pane left-pane-placeholder--coplanner${
        showInlineTree && treeOpen ? ' cowriter-doc-pane--flowdoc-tree-open' : ''
      }`}
      aria-label="项目工作区"
    >
      {showInlineTree ? (
        <CoplannerProjectTreeSidebar
          open={treeOpen}
          onClose={() => setTreeOpen(false)}
          panelId={COPLANNER_TREE_PANEL_ID}
          selectedProjectId={activeId}
          openProjectIds={ids}
          onSelectProject={handleTreeSelectProject}
          onCreateProject={onCreateProject}
        />
      ) : null}
      <div className="cowriter-doc-floating-bar">
        <div className="cowriter-doc-tabs" role="tablist" aria-label="已打开的项目">
          <div className="cowriter-doc-tabs-scroll">
            <div className="cowriter-doc-tabs-track">
              {/* wide-tree 下侧栏 header 已有切换器，这里隐藏目录图标 + 内联切换器，避免并存 */}
              {showInlineTree ? (
                <div className="cowriter-doc-catalog-in-track cowriter-doc-catalog-in-track--combo">
                  <LeftPaneModeMenu
                    mode={layoutMode}
                    onSelectMode={onSelectLayoutMode}
                    activeModes={activeLayoutModes}
                  />
                  <span className="cowriter-doc-lead-divider" aria-hidden />
                  <button
                    type="button"
                    className="cowriter-doc-catalog-inline-btn"
                    onClick={() => setTreeOpen((v) => !v)}
                    title="项目目录"
                    aria-label="打开或关闭项目树"
                    aria-expanded={treeOpen}
                    aria-controls={COPLANNER_TREE_PANEL_ID}
                  >
                    <ListTree size={14} strokeWidth={2} aria-hidden />
                  </button>
                </div>
              ) : null}
              {ids.length >= 1
                ? ids.map((pid) => (
                    <CoplannerProjectTab
                      key={pid}
                      pid={pid}
                      name={nameById[pid]}
                      isActive={pid === activeId}
                      onSelect={handleSelectTab}
                      onCloseTab={handleCloseTab}
                      allowClose
                    />
                  ))
                : null}
            </div>
          </div>
        </div>
        <div className="cowriter-doc-close-slot">
          <button
            type="button"
            className="cowriter-doc-pane-close"
            onClick={onClosePane}
            title="收起整个工作区（恢复单列聊天）"
            aria-label="收起工作区"
          >
            <X size={16} strokeWidth={2} aria-hidden />
          </button>
        </div>
      </div>
      {hasActiveProject ? (
        // 面板非激活（切走的对话）时整棵卸载 ReactFlow 子树：ReactFlow 画布在祖先 visibility:hidden
        // 下仍会穿透背景残留，且会白留一条协作 WS/定时器。切回激活时按 activeId remount 从服务端重载。
        isActive ? (
          <div className="coplanner-graph-host" ref={graphHostRef}>
            <FlowtaskProjectGraphPanel
              key={activeId}
              projectId={activeId}
              userId={userId}
              unorganizedTopOffset={44}
              unorganizedLeftOffset={16}
              sidebarId="coplanner-task-inspector"
              uiSize="small"
              sidebarDefaultWidth={325}
              layout={graphLayout}
              focusTaskRequest={focusTaskRequest}
              onFocusResult={onFocusResult}
              nodeContextMenuExtras={nodeContextMenuExtras}
            />
          </div>
        ) : null
      ) : (
        <CoplannerProjectPicker
          projects={projects}
          loading={loading}
          error={error}
          onSelectProject={onSelectProject}
        />
      )}
    </aside>
  );
}

/**
 * 项目选择器：此对话尚未打开任何 FlowTask 项目时的兜底。列表与项目侧栏同源
 * （/api/flowtask/projects，归档置底 + 名称本地化排序）。选中后由父级加入 openProjectIds 并设为 active。
 */
function CoplannerProjectPicker({ projects, loading, error, onSelectProject }) {
  const sorted = useMemo(() => {
    return [...(Array.isArray(projects) ? projects : [])].sort((a, b) => {
      const aa = a?.archived ? 1 : 0;
      const ab = b?.archived ? 1 : 0;
      if (aa !== ab) return aa - ab;
      return String(a?.name || '').localeCompare(String(b?.name || ''), 'zh-Hans-CN');
    });
  }, [projects]);

  const handlePick = useCallback(
    (proj) => {
      const pid = proj?.id != null ? String(proj.id) : '';
      if (pid) onSelectProject?.(pid, proj);
    },
    [onSelectProject],
  );

  return (
    <div className="left-pane-placeholder__body">
      <div className="coplanner-picker">
        <h3 className="coplanner-picker__title">选择项目</h3>
        <p className="coplanner-picker__hint">此对话尚未打开项目，选择一个开始规划。</p>
        {error ? (
          <p className="coplanner-picker__empty" role="alert">
            {error}
          </p>
        ) : loading && !sorted.length ? (
          <p className="coplanner-picker__empty" aria-live="polite">
            正在加载项目…
          </p>
        ) : sorted.length === 0 ? (
          <p className="coplanner-picker__empty">暂无项目。</p>
        ) : (
          <ul className="coplanner-picker__list">
            {sorted.map((p) => (
              <li key={String(p.id)}>
                <button
                  type="button"
                  className="coplanner-picker__item"
                  onClick={() => handlePick(p)}
                  title={p.name || '(未命名)'}
                >
                  <Folder size={16} strokeWidth={2} aria-hidden className="coplanner-picker__item-icon" />
                  <span className="coplanner-picker__item-name">{p.name || '(未命名)'}</span>
                  {p.archived ? <span className="coplanner-picker__badge">已归档</span> : null}
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

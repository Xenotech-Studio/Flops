import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ChevronRight, Folder, X } from 'lucide-react';
import { fetchUserProjects } from '../flowtaskCoreInit.js';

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
  onSelectProject,
  headerSlot = null,
  open = true,
  onClose = null,
  panelId = null,
  presentation = 'drawer',
}) {
  const overlay = typeof onClose === 'function';
  const isDialog = overlay && presentation === 'dialog';
  const controlled = Array.isArray(projectsProp);
  const [projects, setProjects] = useState(() => (controlled ? projectsProp : []));
  const [loading, setLoading] = useState(!controlled);
  const [error, setError] = useState(null);
  const [showArchived, setShowArchived] = useState(false);
  const listRef = useRef(null);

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
  }, [controlled, projectsProp]);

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
    const name = p.name || '(未命名)';
    return (
      <li key={pid}>
        <button
          type="button"
          className={`coplanner-tree-item${active ? ' coplanner-tree-item--active' : ''}`}
          onClick={() => handlePick(p)}
          title={name}
          aria-current={active ? 'true' : undefined}
        >
          <Folder size={14} strokeWidth={2} aria-hidden className="coplanner-tree-item-icon" />
          <span className="coplanner-tree-item-name">{name}</span>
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
          }${isDialog ? ' cowriter-flowdoc-tree-backdrop--fixed' : ''}`}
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
        <div className="cowriter-flowdoc-tree-panel-body">
          {error ? (
            <p className="cowriter-flowdoc-tree-error">{error}</p>
          ) : loading && !projects.length ? (
            <p className="cowriter-flowdoc-tree-hint">加载中…</p>
          ) : !activeProjects.length && !archivedProjects.length ? (
            <p className="cowriter-flowdoc-tree-hint">暂无项目</p>
          ) : (
            <div className="coplanner-tree-list" ref={listRef}>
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
    </>
  );

  // dialog（居中模态）用 position:fixed 铺满视口。若 DOM 上游存在 transform / filter /
  // contain 等会新建"containing block"的祖先，fixed 会退化为相对该祖先定位 + 被其
  // overflow 裁掉 → 弹窗整块跑到屏外/被切没（看似空白）。挂到 document.body 让 fixed
  // 恒相对视口，免疫任何祖先 CSS。drawer（侧滑）需相对分栏定位，保持原地不 portal。
  if (isDialog && typeof document !== 'undefined') {
    return createPortal(tree, document.body);
  }
  return tree;
}

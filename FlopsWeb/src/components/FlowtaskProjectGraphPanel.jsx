import { LocateFixed } from 'lucide-react';
/**
 * FlowTask 项目图面板：把 flowtask-core 的 FlowChart + TaskInspectorSidebar 嵌进 FlopsWeb。
 *
 * 两处复用同一组件：
 *   - 「任务规划」Tab（FlowtaskProjectDetailPage）：仅传 projectId，走大画布默认布局。
 *   - Coplanner 左栏（CoplannerPane）：传 uiSize='small' + layout='bottom' + bottomPanelSlot + focusTaskRequest +
 *     onFocusResult + nodeContextMenuExtras 等，走窄画布 + 底部详情卡片 + 聚焦跳转 + 节点右键引用。
 *
 * 数据流由 useTaskGraph 接管：projectId 变化 → 拉任务 + 起 WS；FlowChart 写 tasks → diff-sync。
 */

import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ReactFlowProvider } from '@xyflow/react';
import '@xyflow/react/dist/style.css';

import {
    FlowChart,
    TaskInspectorSidebar,
    TaskInspectorBottomPanel,
    TaskAgendaPanel,
    useTaskGraph,
    useTaskViewMode,
    getCoreDeps,
} from '../flowtask-core';
import { setFlowtaskTimeZone, taskApi } from '../flowtaskCoreInit.js';
import {
    getClientInstanceId,
    getDeviceInstanceId,
} from '../flowtask-core';
import { authStorage, requestUserInfo } from '../userSystem';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import CoplannerTaskDetailCard from './CoplannerTaskDetailCard.jsx';
import { DETAIL_CARD_GAP, readDetailCardHeight } from '../utils/coplannerDetailCardHeight.js';
import {
    buildTaskByIdMap,
    computeCivilDayKey,
    EMPTY_MENU_EXTRAS,
    findTaskById,
    msUntilNextCivilDay,
} from './flowtaskGraphPanelModel.js';

const NOOP = () => {};

// Wrap submodule children in React.memo while threading imperative coreDeps inputs
// (timeZone, userId) and civil dayKey through the memo boundary so timezone/user changes
// and midnight cross-day rollovers still propagate, while same-day task-to-task selection
// switches (hidden stays true) and unrelated host re-renders skip expensive
// TaskAgendaPanel -> NextUpTab -> pickNextUp recalculation.
const MemoFlowChart = memo(function MemoFlowChart({ timeZone, userId, ...props }) {
    void timeZone;
    void userId;
    return <FlowChart {...props} />;
});

const MemoTaskAgendaPanel = memo(function MemoTaskAgendaPanel({ timeZone, userId, dayKey, ...props }) {
    void timeZone;
    void userId;
    void dayKey;
    return <TaskAgendaPanel {...props} />;
});

/** chat 任务卡传的 taskId 可能是 8 位 hex 短 id 或完整 UUID，task.id 恒为完整 UUID；双向前缀匹配（≥8 位防误配）。 */
function taskIdMatches(nodeId, tid) {
    const a = String(nodeId ?? '');
    const b = String(tid ?? '');
    if (!a || !b) return false;
    return a === b || (b.length >= 8 && a.startsWith(b)) || (a.length >= 8 && b.startsWith(a));
}

function FlowtaskProjectGraphPanel({
    projectId,
    userId: userIdProp,
    unorganizedTopOffset = 0,
    unorganizedLeftOffset = 0,
    sidebarId = 'project-task-inspector',
    uiSize,
    layout = 'sidebar',
    /** layout='bottom' 时详情卡片的 portal 目标（CoplannerPane 的槽位节点）；未就绪（null）时暂不渲染详情 */
    bottomPanelSlot = null,
    focusTaskRequest = null,
    onFocusResult = null,
    nodeContextMenuExtras = EMPTY_MENU_EXTRAS,
}) {
    const { timeZone } = useDisplaySettings();
    // Core date helpers read this injected identity-scoped setting; it never
    // falls back to the browser/desktop process timezone.
    setFlowtaskTimeZone(timeZone);
    const { userId: authUserId } = authStorage.get();
    const userId = userIdProp || authUserId;

    /** WS 消息按 origin_client_instance_id / userId 滤掉自己，避免环路 */
    const localOriginRef = useRef({
        userId: userId || null,
        tokenHash: null,
        clientInstanceId: getClientInstanceId(),
        deviceId: getDeviceInstanceId(),
    });
    localOriginRef.current.userId = userId || null;


    const taskGraphRef = useRef(null);
    const onRemoteProjectChanged = useCallback(() => {
        taskGraphRef.current?.loadTasks?.({ background: true });
    }, []);

    const taskGraph = useTaskGraph({
        projectId,
        api: taskApi,
        authenticated: Boolean(userId),
        userInfoId: userId || null,
        localOriginRef,
        myTasksView: null,
        calendarView: null,
        onRemoteProjectChanged,
    });
    taskGraphRef.current = taskGraph;

    const {
        tasks,
        setTasks,
        selectedTask,
        setSelectedTask,
        loading: tasksLoading,
        loadTasks,
    } = taskGraph;

    const [sidebarWidth, setSidebarWidth] = useState(0);
    const [centerAfterLoad, setCenterAfterLoad] = useState(null);

    /** 画布跳转由宿主注入：只聚焦，不打开详情；菜单位置紧接「查看 JSON」。
     *  底部日历卡片「下一步」侧栏不需要「引用任务及子树到对话」——按 key 剔除，画布节点菜单
     *  （上面的 FlowChart）不受影响，照常拿完整 extras。flowtask-core 不认业务语义，过滤只能
     *  发生在这层宿主接线处，不能让 key 字符串渗进 submodule。 */
    const agendaNodeContextMenuExtras = useMemo(
        () => [
            {
                key: 'focus_task_in_graph',
                label: '跳转到图中对应位置',
                icon: <LocateFixed size={14} />,
                onClick: (nodeId) => setCenterAfterLoad({ task_id: String(nodeId), openDetails: false }),
            },
            ...nodeContextMenuExtras.filter((item) => item?.key !== 'insert_task_ref_subtree'),
        ],
        [nodeContextMenuExtras, setCenterAfterLoad],
    );


    /* 聚焦请求（来自 chat 端任务工具卡点击）：命中本项目时经 centerAfterLoad 交给 FlowChart——
     * 其内建 settleTimer 会等节点加载后 setCenter + 选中，未找到则继续重试、命中后自清。
     * requestId 去重，避免同一请求重复触发（同任务重复点由 requestId 自增天然区分）。
     *
     * create_task 坑：新建的节点此刻还不在已加载的 tasks 里（图靠 WS/重拉才看得到），直接 setCenterAfterLoad
     * 会被 FlowChart 的"数据已加载但目标缺席"800ms 快速放弃逻辑当成"已删/被过滤"提前丢弃 → create 不聚焦。
     * 故：目标已在图中 → 立即交 FlowChart（update/delete 路径不变）；不在 → 先后台重拉，转入 pendingFocus
     * 等节点到位再交 FlowChart，绕开快速放弃。 */
    const handledFocusReqIdRef = useRef(0);
    // { taskId, startTs, poll }：目标暂不在图中，等后台重拉把新节点带进来再聚焦
    const [pendingFocus, setPendingFocus] = useState(null);
    useEffect(() => {
        const req = focusTaskRequest;
        if (!req || req.requestId == null || req.requestId === handledFocusReqIdRef.current) return;
        // project_id 存在且不属于本项目则忽略（update/delete 无 project_id → 落到当前活动项目）
        if (req.projectId != null && String(req.projectId) !== String(projectId)) return;
        const tid = req.taskId != null ? String(req.taskId).trim() : '';
        if (!tid) return;
        handledFocusReqIdRef.current = req.requestId;
        if (tasks.some((t) => taskIdMatches(t.id, tid))) {
            setPendingFocus(null);
            setCenterAfterLoad(tid);
        } else {
            // 多为刚 create 的新节点：主动后台重拉（不等 WS），转 pendingFocus 等节点出现
            setPendingFocus({ taskId: tid, startTs: Date.now(), poll: 0 });
            loadTasks?.({ background: true });
        }
    }, [focusTaskRequest, projectId, tasks, loadTasks]);

    // pendingFocus 解析：目标节点在后续重拉中出现 → 交 FlowChart 聚焦；~10s 仍未出现 → 判失败回报宿主
    // （飘 toast + resolve 卡片 promise）。WS 未兜住重拉时按 1.5s 轮询兜底，保证最终收敛。
    useEffect(() => {
        if (!pendingFocus) return;
        const tid = pendingFocus.taskId;
        if (tasks.some((t) => taskIdMatches(t.id, tid))) {
            setPendingFocus(null);
            setCenterAfterLoad(tid);
            return;
        }
        if (Date.now() - pendingFocus.startTs >= 10000) {
            setPendingFocus(null);
            onFocusResult && onFocusResult(tid, false);
            return;
        }
        const timer = setTimeout(() => {
            loadTasks?.({ background: true });
            setPendingFocus((p) => (p && p.taskId === tid ? { ...p, poll: p.poll + 1 } : p));
        }, 1500);
        return () => clearTimeout(timer);
    }, [pendingFocus, tasks, loadTasks, onFocusResult]);

    // 切项目时丢弃指向旧项目的 pendingFocus，避免其在新项目里找不到节点、10s 后误报失败
    useEffect(() => {
        setPendingFocus(null);
    }, [projectId]);

    /** 选中任务的视图模式（'sidebar'=右侧详情栏 + 极简工具栏 | 'toolbar'=完整浮动工具栏、无详情栏）
     *  + 持久化，走 flowtask-core 的 useTaskViewMode（FlopsWeb 默认落浏览器 localStorage）。 */
    const { taskViewMode, onTaskViewModeChange } = useTaskViewMode({
        sidebarId,
        layout,
        selectedTaskId: selectedTask?.id ?? null,
    });

    // 负责人指派候选：走 shell 注入的 fetchUserCandidates（聚合网关 /api/flowtask/projects
    // 里各项目的成员），与 FlowTask 独立站同源。嵌入宿主原来恒传空数组 → coplanner 指派
    // 下拉零选项；这里拉真实候选并映射成 userId 字符串数组喂给 FlowChart/详情栏。
    const [userOptions, setUserOptions] = useState([]);
    useEffect(() => {
        if (!userId) { setUserOptions([]); return; }
        const controller = new AbortController();
        let alive = true;
        Promise.resolve(getCoreDeps().fetchUserCandidates?.({ signal: controller.signal }))
            .then((list) => {
                if (!alive || !Array.isArray(list)) return;
                setUserOptions(
                    Array.from(new Set(list.map((o) => String(o?.userId || '')).filter(Boolean))),
                );
            })
            .catch((err) => {
                if (err?.name !== 'AbortError') {
                    console.warn('[FlowtaskProjectGraphPanel] fetchUserCandidates failed:', err);
                }
            });
        return () => { alive = false; controller.abort(); };
    }, [userId, projectId]);
    const projects = useMemo(() => [], []);

    const taskByIdMap = useMemo(() => buildTaskByIdMap(tasks), [tasks]);

    const handleNodeSelect = useCallback(
        (nodeId) => {
            if (!nodeId) {
                setSelectedTask(null);
                return;
            }
            const t = findTaskById(taskByIdMap, nodeId);
            if (t) setSelectedTask(t);
        },
        [taskByIdMap, setSelectedTask],
    );

    const handleCloseInspector = useCallback(() => {
        setSelectedTask(null);
    }, [setSelectedTask]);

    const handleInspectorTaskChange = useCallback(
        (next) => {
            if (!next || next.id == null) return;
            setTasks((prev) => prev.map((t) => (String(t.id) === String(next.id) ? next : t)));
            setSelectedTask(next);
        },
        [setTasks, setSelectedTask],
    );

    // 日程占位里勾选完成：只写回 tasks（diff-sync），不切到详情
    const handleAgendaTaskChange = useCallback(
        (next) => {
            if (!next || next.id == null) return;
            setTasks((prev) => prev.map((t) => (String(t.id) === String(next.id) ? next : t)));
        },
        [setTasks],
    );

    const reloadProjectTasks = useCallback(() => {
        loadTasks?.({ background: true });
    }, [loadTasks]);

    // 底部卡片布局：coplanner 恒传 layout='bottom' + bottomPanelSlot（其 aside 之后的槽位）。
    // CoplannerTaskDetailCard portal 到槽位，成为流程图卡片下方的独立第二张卡，sidebar 模式下常驻：
    // 选中任务 → 任务详情（TaskInspectorBottomPanel，右上角「返回日历」）；未选中 → 日程占位
    // （TaskAgendaPanel：左月历 + 右当日任务）。画布不再让出右侧栏宽度。「任务规划」Tab 走默认右侧栏。
    const isBottomLayout = layout === 'bottom';
    const [agendaDayKey, setAgendaDayKey] = useState(() => computeCivilDayKey(timeZone));
    useEffect(() => {
        if (!isBottomLayout || taskViewMode !== 'sidebar') return undefined;
        let timer = null;
        const syncDayKey = () => {
            const nextKey = computeCivilDayKey(timeZone);
            setAgendaDayKey((prev) => (prev === nextKey ? prev : nextKey));
            if (timer != null) clearTimeout(timer);
            timer = setTimeout(syncDayKey, msUntilNextCivilDay(timeZone));
        };
        syncDayKey();
        const onVisibilityChange = () => {
            if (typeof document !== 'undefined' && document.visibilityState === 'visible') {
                syncDayKey();
            }
        };
        if (typeof document !== 'undefined') {
            document.addEventListener('visibilitychange', onVisibilityChange);
        }
        return () => {
            if (timer != null) clearTimeout(timer);
            if (typeof document !== 'undefined') {
                document.removeEventListener('visibilitychange', onVisibilityChange);
            }
        };
    }, [isBottomLayout, taskViewMode, timeZone]);
    // 详情面板（右侧栏 / 底部卡片）当前是否已渲染——与下方渲染条件同口径。底部卡片 sidebar 模式下常驻，
    // 不依赖 selectedTask。用于聚焦补偿：已开则本次跳转不会再收缩画布，补偿归零，避免二次跳过头。
    const focusPanelOpen = taskViewMode === 'sidebar' && (isBottomLayout || selectedTask != null);

    if (!projectId) {
        return (
            <p className="flowtask-project-detail-empty" style={{ padding: '12px 16px' }}>
                未选中项目
            </p>
        );
    }

    return (
        <div
            className="ftc-root"
            style={{
                position: 'relative',
                display: 'flex',
                flexDirection: 'row',
                width: '100%',
                height: '100%',
                minHeight: 0,
            }}
        >
            <div
                style={{
                    position: 'relative',
                    flex: 1,
                    minWidth: 0,
                    minHeight: 0,
                    opacity: tasksLoading ? 0.4 : 1,
                    transition: 'opacity 0.2s',
                }}
            >
                <ReactFlowProvider>
                    <MemoFlowChart
                        timeZone={timeZone}
                        userId={userId}
                        projectId={projectId}
                        tasks={tasks}
                        setTasks={setTasks}
                        sideBarWidth={isBottomLayout ? 0 : (taskViewMode === 'sidebar' ? sidebarWidth : 0)}
                        taskViewMode={taskViewMode}
                        onTaskViewModeChange={onTaskViewModeChange}
                        userOptions={userOptions}
                        requestUserInfo={requestUserInfo}
                        onNodeSelect={handleNodeSelect}
                        externalSelection={selectedTask ? selectedTask.id : null}
                        centerAfterLoad={centerAfterLoad}
                        setCenterAfterLoad={setCenterAfterLoad}
                        onFocusResult={onFocusResult}
                        nodeContextMenuExtras={nodeContextMenuExtras}
                        projectViewMode="flowchart"
                        projects={projects}
                        reloadProjectTasks={reloadProjectTasks}
                        onFlowInteractionLockDelta={NOOP}
                        broadcastCollabPresence={NOOP}
                        applyInspectorTaskToStore={handleInspectorTaskChange}
                        onTitleChanging={NOOP}
                        unorganizedTopOffset={unorganizedTopOffset}
                        unorganizedLeftOffset={unorganizedLeftOffset}
                        uiSize={uiSize}
                        // 聚焦任务（chat 任务卡跳转）时的目标缩放：coplanner small 模式画布窄，用更小的
                        // 缩放 1.2 避免节点顶满视口；标准（项目页大画布）沿用 2。
                        focusZoom={uiSize === 'small' ? 1.2 : 2}
                        // 聚焦补偿：只在「本次跳转会新开面板、画布随后收缩」时给真实尺寸；面板已开（focusPanelOpen）
                        // 时画布已是收缩态、本次不再变化 → 传 0，否则会二次补偿把节点推过头（二次跳 bug）。
                        // 右侧栏 = 面板将开启的宽度（用当前/上次宽度）；底部卡片 = 持久化高度 + 两卡接缝。
                        focusSideBarWidth={(!focusPanelOpen && !isBottomLayout) ? sidebarWidth : 0}
                        focusBottomPanelHeight={(!focusPanelOpen && isBottomLayout) ? readDetailCardHeight() + DETAIL_CARD_GAP : 0}
                    />
                </ReactFlowProvider>
            </div>
            {isBottomLayout && taskViewMode === 'sidebar' && bottomPanelSlot ? createPortal(
                <CoplannerTaskDetailCard>
                    {selectedTask ? (
                        <TaskInspectorBottomPanel
                            task={selectedTask}
                            onTaskChange={handleInspectorTaskChange}
                            onClose={handleCloseInspector}
                            bottomBackLabel="返回日历"
                            userOptions={userOptions}
                            requestUserInfo={requestUserInfo}
                            projects={projects}
                            reloadProjectTasks={reloadProjectTasks}
                            uiSize={uiSize}
                        />
                    ) : null}
                    {/* 看详情时只隐藏不卸载：「返回日历」回到原先选中的日期 / 折叠状态 */}
                    <MemoTaskAgendaPanel
                        timeZone={timeZone}
                        userId={userId}
                        dayKey={agendaDayKey}
                        projectId={projectId}
                        hidden={selectedTask != null}
                        tasks={tasks}
                        onTaskSelect={setSelectedTask}
                        onTaskChange={handleAgendaTaskChange}
                        setTasks={setTasks}
                        reloadProjectTasks={reloadProjectTasks}
                        projects={projects}
                        requestUserInfo={requestUserInfo}
                        nodeContextMenuExtras={agendaNodeContextMenuExtras}
                        uiSize={uiSize}
                    />
                </CoplannerTaskDetailCard>,
                bottomPanelSlot,
            ) : null}
            {!isBottomLayout && selectedTask && taskViewMode === 'sidebar' ? (
                <TaskInspectorSidebar
                    task={selectedTask}
                    onTaskChange={handleInspectorTaskChange}
                    onClose={handleCloseInspector}
                    onWidthChange={setSidebarWidth}
                    userOptions={userOptions}
                    requestUserInfo={requestUserInfo}
                    projects={projects}
                    reloadProjectTasks={reloadProjectTasks}
                    uiSize={uiSize}
                    sidebarId={sidebarId}
                />
            ) : null}
        </div>
    );
}

export default memo(FlowtaskProjectGraphPanel);

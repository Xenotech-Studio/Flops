/**
 * FlowTask 项目图面板：把 flowtask-core 的 FlowChart + TaskInspectorSidebar 嵌进 FlopsWeb。
 *
 * 两处复用同一组件：
 *   - 「任务规划」Tab（FlowtaskProjectDetailPage）：仅传 projectId，走大画布默认布局。
 *   - Coplanner 左栏（CoplannerPane）：传 uiSize='small' + layout + focusTaskRequest + onFocusResult +
 *     nodeContextMenuExtras 等，走窄画布 + 长宽比自适应（sidebar/bottom）+ 聚焦跳转 + 节点右键引用。
 *
 * 数据流由 useTaskGraph 接管：projectId 变化 → 拉任务 + 起 WS；FlowChart 写 tasks → diff-sync。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ReactFlowProvider } from '@xyflow/react';
import '@xyflow/react/dist/style.css';

import {
    FlowChart,
    TaskInspectorSidebar,
    TaskInspectorBottomPanel,
    useTaskGraph,
    useTaskViewMode,
} from '../flowtask-core';
import { taskApi } from '../flowtaskCoreInit.js';
import {
    getClientInstanceId,
    getDeviceInstanceId,
} from '../flowtask-core';
import { authStorage, requestUserInfo } from '../userSystem';

const NOOP = () => {};

export default function FlowtaskProjectGraphPanel({
    projectId,
    userId: userIdProp,
    unorganizedTopOffset = 0,
    unorganizedLeftOffset = 0,
    sidebarId = 'project-task-inspector',
    uiSize,
    sidebarDefaultWidth,
    layout = 'sidebar',
    focusTaskRequest = null,
    onFocusResult = null,
    nodeContextMenuExtras = [],
}) {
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

    /* 聚焦请求（来自 chat 端任务工具卡点击）：命中本项目时经 centerAfterLoad 交给 FlowChart——
     * 其内建 settleTimer 会等节点加载后 setCenter + 选中，未找到则继续重试、命中后自清。
     * requestId 去重，避免同一请求重复触发（同任务重复点由 requestId 自增天然区分）。 */
    const handledFocusReqIdRef = useRef(0);
    useEffect(() => {
        const req = focusTaskRequest;
        if (!req || req.requestId == null || req.requestId === handledFocusReqIdRef.current) return;
        // project_id 存在且不属于本项目则忽略（update/delete 无 project_id → 落到当前活动项目）
        if (req.projectId != null && String(req.projectId) !== String(projectId)) return;
        const tid = req.taskId != null ? String(req.taskId).trim() : '';
        if (!tid) return;
        handledFocusReqIdRef.current = req.requestId;
        setCenterAfterLoad(tid);
    }, [focusTaskRequest, projectId]);

    /** 选中任务的视图模式（'sidebar'=右侧详情栏 + 极简工具栏 | 'toolbar'=完整浮动工具栏、无详情栏）
     *  + 持久化，走 flowtask-core 的 useTaskViewMode（FlopsWeb 默认落浏览器 localStorage）。 */
    const { taskViewMode, onTaskViewModeChange } = useTaskViewMode({
        sidebarId,
        layout,
        selectedTaskId: selectedTask?.id ?? null,
    });

    const userOptions = useMemo(() => [], []);
    const projects = useMemo(() => [], []);

    const handleNodeSelect = useCallback(
        (nodeId) => {
            if (!nodeId) {
                setSelectedTask(null);
                return;
            }
            const t = tasks.find((x) => String(x.id) === String(nodeId));
            if (t) setSelectedTask(t);
        },
        [tasks, setSelectedTask],
    );

    const handleInspectorTaskChange = useCallback(
        (next) => {
            if (!next || next.id == null) return;
            setTasks((prev) => prev.map((t) => (String(t.id) === String(next.id) ? next : t)));
            setSelectedTask(next);
        },
        [setTasks, setSelectedTask],
    );

    const reloadProjectTasks = useCallback(() => {
        loadTasks?.({ background: true });
    }, [loadTasks]);

    // 底部面板布局：coplanner 区域长宽比不足时由宿主传 layout='bottom'。
    // 此时任务详情改挂画布下方（TaskInspectorBottomPanel），画布不再让出右侧栏宽度。
    const isBottomLayout = layout === 'bottom';
    // 详情面板（右侧栏 / 底部）当前是否已渲染——与下方渲染条件（selectedTask && taskViewMode==='sidebar'）同口径。
    // 用于聚焦补偿：已开则本次跳转不会再收缩画布，补偿归零，避免二次跳过头。
    const focusPanelOpen = selectedTask != null && taskViewMode === 'sidebar';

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
                flexDirection: isBottomLayout ? 'column' : 'row',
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
                    <FlowChart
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
                        focusSideBarWidth={(!focusPanelOpen && !isBottomLayout) ? (sidebarWidth || sidebarDefaultWidth || 0) : 0}
                        focusBottomPanelHeight={(!focusPanelOpen && isBottomLayout) ? 220 : 0}
                    />
                </ReactFlowProvider>
            </div>
            {selectedTask && taskViewMode === 'sidebar' ? (
                isBottomLayout ? (
                    <TaskInspectorBottomPanel
                        task={selectedTask}
                        onTaskChange={handleInspectorTaskChange}
                        onClose={() => setSelectedTask(null)}
                        userOptions={userOptions}
                        requestUserInfo={requestUserInfo}
                        projects={projects}
                        reloadProjectTasks={reloadProjectTasks}
                        uiSize={uiSize}
                    />
                ) : (
                    <TaskInspectorSidebar
                        task={selectedTask}
                        onTaskChange={handleInspectorTaskChange}
                        onClose={() => setSelectedTask(null)}
                        onWidthChange={setSidebarWidth}
                        userOptions={userOptions}
                        requestUserInfo={requestUserInfo}
                        projects={projects}
                        reloadProjectTasks={reloadProjectTasks}
                        uiSize={uiSize}
                        sidebarId={sidebarId}
                        defaultWidth={sidebarDefaultWidth}
                    />
                )
            ) : null}
        </div>
    );
}

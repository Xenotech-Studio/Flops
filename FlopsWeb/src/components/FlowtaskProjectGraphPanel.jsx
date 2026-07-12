/**
 * 「任务规划」Tab 主体：把 flowtask-core 的 FlowChart + TaskInspectorSidebar 嵌进 FlopsWeb。
 *
 * 数据流由 useTaskGraph 接管：projectId 变化 → 拉任务 + 起 WS；FlowChart 写 tasks → diff-sync。
 * 协作 lock / 周期月历 / 标题暂存 / chore 区等高级特性给安全默认值，待后续按需启用。
 */

import { useCallback, useMemo, useRef, useState } from 'react';
import { ReactFlowProvider } from '@xyflow/react';
import '@xyflow/react/dist/style.css';

import {
    FlowChart,
    TaskInspectorSidebar,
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

export default function FlowtaskProjectGraphPanel({ projectId }) {
    const { userId } = authStorage.get();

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

    /** 选中任务的视图模式（'sidebar'=右侧详情栏 + 极简工具栏 | 'toolbar'=完整浮动工具栏、无详情栏）
     *  + 持久化，走 flowtask-core 的 useTaskViewMode（FlopsWeb 默认落浏览器 localStorage）。 */
    const { taskViewMode, onTaskViewModeChange } = useTaskViewMode({
        sidebarId: 'project-task-inspector',
        layout: 'sidebar',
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
                    <FlowChart
                        projectId={projectId}
                        tasks={tasks}
                        setTasks={setTasks}
                        sideBarWidth={taskViewMode === 'sidebar' ? sidebarWidth : 0}
                        taskViewMode={taskViewMode}
                        onTaskViewModeChange={onTaskViewModeChange}
                        userOptions={userOptions}
                        requestUserInfo={requestUserInfo}
                        onNodeSelect={handleNodeSelect}
                        externalSelection={selectedTask ? selectedTask.id : null}
                        centerAfterLoad={centerAfterLoad}
                        setCenterAfterLoad={setCenterAfterLoad}
                        projectViewMode="flowchart"
                        projects={projects}
                        reloadProjectTasks={reloadProjectTasks}
                        onFlowInteractionLockDelta={NOOP}
                        broadcastCollabPresence={NOOP}
                        applyInspectorTaskToStore={handleInspectorTaskChange}
                        onTitleChanging={NOOP}
                    />
                </ReactFlowProvider>
            </div>
            {selectedTask && taskViewMode === 'sidebar' ? (
                <TaskInspectorSidebar
                    task={selectedTask}
                    onTaskChange={handleInspectorTaskChange}
                    onClose={() => setSelectedTask(null)}
                    onWidthChange={setSidebarWidth}
                    userOptions={userOptions}
                    requestUserInfo={requestUserInfo}
                    projects={projects}
                    reloadProjectTasks={reloadProjectTasks}
                />
            ) : null}
        </div>
    );
}

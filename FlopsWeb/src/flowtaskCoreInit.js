/**
 * FlopsWeb 侧 flowtask-core 依赖注入桥。
 *
 * 在 main.jsx 顶部 import 一次即可（必须在任何 flowtask-core 组件渲染之前，
 * 且必须晚于 userSystem initSync —— 这样 authStorage 用的是 flops_ 前缀）。
 *
 * core 不持有任何 fetch / 解析。所有 HTTP / WebSocket 都在本壳层完成；
 * Flops 网关把上游 FlowTaskServer 的裸数组包成 `{tasks|projects|ids: ...}` envelope，
 * 这里负责拆。
 */

import {
    configureFlowTaskCore,
    getClientInstanceId,
} from './flowtask-core';
import {
    authStorage,
    getAuthParams,
    requestUserInfo,
    peekUserInfo,
} from './userSystem';
import { uploadFileToURL } from './apis/file_to_url.js';
import TaskFileCard from './components/TaskFileCard.jsx';

const FLOWTASK_BASE = '/api/flowtask';

const buildAuthHeaders = () => {
    const { accessToken } = authStorage.get();
    const headers = { 'X-Client-Instance-Id': getClientInstanceId() };
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
    return headers;
};

const getMutationHeaders = () => ({
    'Content-Type': 'application/json',
    ...buildAuthHeaders(),
});

const buildQuery = (paramsObj = {}) => {
    const parts = [];
    for (const [k, v] of Object.entries(paramsObj)) {
        if (v !== undefined && v !== null && v !== '') {
            parts.push(`${encodeURIComponent(k)}=${encodeURIComponent(v)}`);
        }
    }
    return parts.length ? `?${parts.join('&')}` : '';
};

const url = (path) => `${FLOWTASK_BASE}${path}`;

const fetchTasks = ({ projectId, onlyMine = false } = {}, onResult = () => {}) => {
    const query = {};
    if (projectId) query.project_id = projectId;
    if (onlyMine) Object.assign(query, getAuthParams());

    fetch(url('/tasks') + buildQuery(query), { headers: buildAuthHeaders() })
        .then((r) => r.json())
        .then((data) => {
            // Flops 网关把上游裸数组包了一层：{ tasks: [...] }
            const list = Array.isArray(data) ? data : (Array.isArray(data?.tasks) ? data.tasks : []);
            onResult(list);
        })
        .catch((err) => {
            console.error('[flowtaskCoreInit] fetchTasks failed:', err);
            onResult([]);
        });
};

const allocateTaskIds = async (count = 1) => {
    const n = Math.min(50, Math.max(1, parseInt(String(count), 10) || 1));
    try {
        const res = await fetch(url(`/allocate_task_ids?count=${n}`), { headers: getMutationHeaders() });
        if (!res.ok) {
            console.error('[flowtaskCoreInit] allocate_task_ids failed', await res.text());
            return [];
        }
        const data = await res.json();
        return Array.isArray(data?.ids) ? data.ids : [];
    } catch (err) {
        console.error('[flowtaskCoreInit] allocate_task_ids error', err);
        return [];
    }
};

const addTask = async (taskBody) => {
    if (!taskBody || typeof taskBody !== 'object') {
        console.error('[flowtaskCoreInit] addTask: invalid taskBody', taskBody);
        return false;
    }
    try {
        const res = await fetch(url('/add_task'), {
            method: 'POST',
            headers: getMutationHeaders(),
            body: JSON.stringify(taskBody),
        });
        if (!res.ok) {
            console.error('[flowtaskCoreInit] add_task failed:', await res.text());
            return false;
        }
        const data = await res.json();
        const createdId = data?.task?.id != null ? String(data.task.id) : null;
        if (!createdId) {
            console.error('[flowtaskCoreInit] add_task: response missing task.id', data);
            return false;
        }
        return createdId;
    } catch (err) {
        console.error('[flowtaskCoreInit] add_task error:', err);
        return false;
    }
};

const updateTask = async (taskBody) => {
    try {
        // 后端 update_tasks 硬拒收 project_id（跨项目移动须走 move_task_to_project），
        // 而 diff-sync 会把整条 task 对象回传——服务端加载的 task 自带 project_id，
        // 若不剥掉则任何已存在任务的编辑/拖动都会 400。后端按 id 反查回填 project_id，故此处剥掉无副作用。
        // 同理剥掉 users：diff-sync 回传的 users 会触发后端"不能移除自己"的负责人改写校验，
        // 只要负责人非当前用户（改过负责人的任务）就整体 400。位置/relPos 更新与 users 无关，故一并剥离。
        let body = taskBody;
        if (body && typeof body === 'object' && ('project_id' in body || 'users' in body)) {
            body = { ...body };
            delete body.project_id;
            delete body.users;
        }
        const res = await fetch(url('/update_tasks'), {
            method: 'POST',
            headers: getMutationHeaders(),
            body: JSON.stringify(body),
        });
        if (!res.ok) {
            console.error('[flowtaskCoreInit] update_tasks failed:', await res.text());
        }
    } catch (err) {
        console.error('[flowtaskCoreInit] update_tasks error:', err);
    }
};

const deleteTask = async (taskId) => {
    try {
        const res = await fetch(url('/delete_task'), {
            method: 'POST',
            headers: getMutationHeaders(),
            body: JSON.stringify({ task_id: taskId }),
        });
        if (!res.ok) {
            console.error('[flowtaskCoreInit] delete_task failed:', await res.text());
            return false;
        }
        return true;
    } catch (err) {
        console.error('[flowtaskCoreInit] delete_task error:', err);
        return false;
    }
};

const moveTaskToProject = async (taskId, targetProjectId, globalPosition) => {
    try {
        const res = await fetch(url('/move_task_to_project'), {
            method: 'POST',
            headers: getMutationHeaders(),
            body: JSON.stringify({
                task_id: taskId,
                target_project_id: targetProjectId,
                global_position: globalPosition || null,
            }),
        });
        if (!res.ok) {
            const text = await res.text();
            console.error('[flowtaskCoreInit] move_task_to_project failed:', text);
            return { ok: false, error: text };
        }
        const result = await res.json();
        return { ok: true, result };
    } catch (err) {
        console.error('[flowtaskCoreInit] move_task_to_project error:', err);
        return { ok: false, error: String(err) };
    }
};

const openProjectSocket = (projectId, extraParams = {}) => {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const params = new URLSearchParams();
    const merged = { ...getAuthParams(), ...extraParams };
    for (const [k, v] of Object.entries(merged)) {
        if (v !== undefined && v !== null && v !== '') {
            params.set(k, v);
        }
    }
    const qs = params.toString();
    const wsUrl = `${protocol}//${window.location.host}${FLOWTASK_BASE}/ws/project/${encodeURIComponent(projectId)}${qs ? `?${qs}` : ''}`;
    return new WebSocket(wsUrl);
};

const taskApi = {
    fetchTasks,
    allocateTaskIds,
    addTask,
    updateTask,
    deleteTask,
    moveTaskToProject,
    openProjectSocket,
};

/** Inspector 委托人候选：从用户参与的项目里聚合 user 频次。 */
const fetchUserCandidates = async ({ fallbackUserOptions = [], signal } = {}) => {
    const fallback = () =>
        Array.from(new Set(fallbackUserOptions.map((u) => String(u)))).map((userId) => ({
            userId,
            count: 1,
        }));
    const { userId, accessToken } = authStorage.get();
    if (!userId) return fallback();
    const qs = new URLSearchParams({ user_id: userId });
    if (accessToken) qs.set('access_token', accessToken);
    try {
        const res = await fetch(url(`/projects?${qs.toString()}`), { signal });
        if (!res.ok) return fallback();
        const data = await res.json();
        // 网关返回 { projects: [...] }；兼容裸数组
        const projects = Array.isArray(data) ? data : (Array.isArray(data?.projects) ? data.projects : []);
        const freq = new Map();
        projects.forEach((p) => {
            (Array.isArray(p?.users) ? p.users : []).forEach((uid) => {
                const id = String(uid);
                freq.set(id, (freq.get(id) || 0) + 1);
            });
        });
        const list = Array.from(freq.entries()).map(([uid, count]) => ({ userId: uid, count }));
        list.sort((a, b) => b.count - a.count || (a.userId > b.userId ? 1 : -1));
        if (list.length) return list;
    } catch (err) {
        if (err?.name !== 'AbortError') {
            console.warn('[flowtaskCoreInit] fetchUserCandidates failed:', err);
        }
    }
    return fallback();
};

const fetchUserProjects = async () => {
    const { userId, accessToken } = authStorage.get();
    if (!userId) return [];
    const qs = new URLSearchParams({ user_id: userId });
    if (accessToken) qs.set('access_token', accessToken);
    try {
        const res = await fetch(url(`/projects?${qs.toString()}`));
        if (!res.ok) return [];
        const data = await res.json();
        return Array.isArray(data) ? data : (Array.isArray(data?.projects) ? data.projects : []);
    } catch (err) {
        console.warn('[flowtaskCoreInit] fetchUserProjects failed:', err);
        return [];
    }
};

configureFlowTaskCore({
    taskApi,
    getAuthHeaders: buildAuthHeaders,
    getAuthParams: () => getAuthParams(),
    getUserId: () => authStorage.get().userId || null,
    getMutationHeaders,
    uploadFileToURL,
    peekUserInfo,
    requestUserInfo,
    fetchUserCandidates,
    fetchUserProjects,
    FileCard: TaskFileCard,
});

export { taskApi, getMutationHeaders, fetchUserProjects };

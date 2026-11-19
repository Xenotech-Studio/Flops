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
import { configureFlowdocTimeZoneGetter } from './flowdoc-editor-core/timePolicy.js';
import { configureChatTime } from './flops-chat-ui/utils/formatMessageTime.js';
import { parseInstant as parseChatInstant } from './flowtask-core/utils/timezone.js';
import {
    getCurrentUserTimeZone,
    setCurrentUserTimeZone,
} from './utils/timeZoneState.js';

const FLOWTASK_BASE = '/api/flowtask';
import { getBeaconDeviceId } from './lib/deviceIdentity.js';

configureFlowdocTimeZoneGetter(getCurrentUserTimeZone);
configureChatTime({ getUserTimeZone: getCurrentUserTimeZone, parseUserInstant: parseChatInstant });

/** Called by the authenticated shell before FlowTask UI renders. */
export function setFlowtaskTimeZone(value) {
    setCurrentUserTimeZone(value);
}

export function getFlowtaskTimeZone() {
    return getCurrentUserTimeZone();
}

const buildAuthHeaders = () => {
    const { accessToken } = authStorage.get();
    const headers = {
        'X-Client-Instance-Id': getClientInstanceId(),
        'X-Flops-Time-Zone': getCurrentUserTimeZone(),
    };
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
        return { ...data.task, id: createdId };
    } catch (err) {
        console.error('[flowtaskCoreInit] add_task error:', err);
        return false;
    }
};

const updateTask = async (taskBody) => {
    try {
        // 后端 update_tasks 现为纯代理（零鉴权、不锁 project_id/users/creator），
        // 整条 task 对象原样透传给上游 FlowTaskServer 即可，无需剥字段。
        const res = await fetch(url('/update_tasks'), {
            method: 'POST',
            headers: getMutationHeaders(),
            body: JSON.stringify(taskBody),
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
    merged.origin_device_id = getBeaconDeviceId();
    for (const [k, v] of Object.entries(merged)) {
        if (v !== undefined && v !== null && v !== '') {
            params.set(k, v);
        }
    }
    const qs = params.toString();
    const wsUrl = `${protocol}//${window.location.host}${FLOWTASK_BASE}/ws/project/${encodeURIComponent(projectId)}${qs ? `?${qs}` : ''}`;
    return new WebSocket(wsUrl);
};

const fetchProjectEvents = async (projectId, { limit = 50, cursor, signal } = {}) => {
    const query = buildQuery({ limit, cursor });
    const response = await fetch(url(`/projects/${encodeURIComponent(projectId)}/events`) + query,
        { headers: buildAuthHeaders(), signal });
    if (!response.ok) throw new Error(`Activity request failed (${response.status})`);
    const page = await response.json();
    if (!Array.isArray(page.items)) throw new Error('Invalid activity response');
    return page;
};

const taskApi = {
    fetchProjectEvents,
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
    const { userId } = authStorage.get();
    if (!userId) return fallback();
    try {
        // 走 Flops 网关（/api/flowtask/projects）：网关用 Authorization: Bearer 认证调用者
        // 并从 token 反解 user_id，query 里的 access_token/user_id 一律忽略。必须带鉴权头，
        // 否则 get_current_user_id 直接 401（fetchTasks 一直是这么做的，这两个 /projects 漏了）。
        const res = await fetch(url('/projects'), { signal, headers: buildAuthHeaders() });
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
    const { userId } = authStorage.get();
    if (!userId) return [];
    try {
        // 同 fetchUserCandidates：Flops 网关按 Authorization: Bearer 认证，缺鉴权头即 401。
        // 原来只把 access_token 塞进 query（网关无视）→ 输入区弹窗拉项目恒 401、列表空白。
        const res = await fetch(url('/projects'), { headers: buildAuthHeaders() });
        if (!res.ok) return [];
        const data = await res.json();
        return Array.isArray(data) ? data : (Array.isArray(data?.projects) ? data.projects : []);
    } catch (err) {
        console.warn('[flowtaskCoreInit] fetchUserProjects failed:', err);
        return [];
    }
};

/** 项目 upsert（EditProjectModal 保存用）。网关按 project id 走 POST /projects/{id}。 */
const updateProject = async (projectData) => {
    const pid = projectData?.id != null ? String(projectData.id).trim() : '';
    if (!pid) return false;
    try {
        const res = await fetch(url(`/projects/${encodeURIComponent(pid)}`), {
            method: 'POST',
            headers: getMutationHeaders(),
            body: JSON.stringify(projectData),
        });
        if (!res.ok) {
            console.error('[flowtaskCoreInit] updateProject failed:', await res.text());
            return false;
        }
        return true;
    } catch (err) {
        console.error('[flowtaskCoreInit] updateProject error:', err);
        return false;
    }
};

/** 删除项目（侧栏右键删除 / EditProjectModal 删除项目）。网关 DELETE /projects/{id}。 */
const deleteProject = async (projectId) => {
    const pid = projectId != null ? String(projectId).trim() : '';
    if (!pid) return false;
    try {
        const res = await fetch(url(`/projects/${encodeURIComponent(pid)}`), {
            method: 'DELETE',
            headers: getMutationHeaders(),
        });
        if (!res.ok) {
            console.error('[flowtaskCoreInit] deleteProject failed:', await res.text());
            return false;
        }
        return true;
    } catch (err) {
        console.error('[flowtaskCoreInit] deleteProject error:', err);
        return false;
    }
};

configureFlowTaskCore({
    taskApi,
    getAuthHeaders: buildAuthHeaders,
    getAuthParams: () => getAuthParams(),
    getUserId: () => authStorage.get().userId || null,
    getTimeZone: getCurrentUserTimeZone,
    getMutationHeaders,
    uploadFileToURL,
    peekUserInfo,
    requestUserInfo,
    fetchUserCandidates,
    fetchUserProjects,
    updateProject,
    deleteProject,
    FileCard: TaskFileCard,
});

export { taskApi, getMutationHeaders, fetchUserProjects };

import React, { useMemo } from "react";
import BackgroundTasksPill from "../flops-chat-ui/BackgroundTasksPill.jsx";
import ExecutorTaskDetailModal from "./ExecutorTaskDetailModal.jsx";
export default function ComposerExecutorPill({ getAuthHeaders, ...props }) {
  const coreApi = useMemo(() => {
    const get = async path => {
      const response = await fetch(path, {headers: getAuthHeaders?.() || {}});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.json();
    };
    return {
      // 别人共享给我的执行端：名字后缀 "· shared"，胶囊 / 下拉里一眼可辨（数据里另有 shared 字段）。
      localExecutorDevices: async () => {
        const payload = await get('/api/local_executor/devices');
        const devices = Array.isArray(payload?.devices) ? payload.devices : [];
        return {
          ...payload,
          devices: devices.map(d => (d?.shared ? {...d, device_name: `${d.device_name || d.raw_device_id || d.device_id} · shared`} : d)),
        };
      },
      localExecutorBgTasks: ({deviceId}) => get(`/api/local_executor/${encodeURIComponent(deviceId)}/bg_tasks?running_only=true`),
      localExecutorBgTaskDetail: ({deviceId, taskId, tailBytes}) => get(`/api/local_executor/${encodeURIComponent(deviceId)}/bg_tasks/${encodeURIComponent(taskId)}?tail_bytes=${tailBytes}`),
    };
  }, [getAuthHeaders]);
  return <BackgroundTasksPill {...props} coreApi={coreApi} DetailModal={ExecutorTaskDetailModal} active />;
}

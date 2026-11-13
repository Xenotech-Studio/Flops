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
      localExecutorDevices: () => get('/api/local_executor/devices'),
      localExecutorBgTasks: ({deviceId}) => get(`/api/local_executor/${encodeURIComponent(deviceId)}/bg_tasks?running_only=true`),
      localExecutorBgTaskDetail: ({deviceId, taskId, tailBytes}) => get(`/api/local_executor/${encodeURIComponent(deviceId)}/bg_tasks/${encodeURIComponent(taskId)}?tail_bytes=${tailBytes}`),
    };
  }, [getAuthHeaders]);
  return <BackgroundTasksPill {...props} coreApi={coreApi} DetailModal={ExecutorTaskDetailModal} active />;
}

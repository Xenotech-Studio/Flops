import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Monitor, Loader2, CheckCircle2, AlertCircle } from "lucide-react";
import { UsageHoverTooltip } from "../flops-chat-ui";
import ExecutorTaskDetailModal from "./ExecutorTaskDetailModal.jsx";
import "./ComposerExecutorPill.css";

const REFRESH_INTERVAL_MS = 4000;
const FETCH_TIMEOUT_MS = 8000;

function formatRuntime(seconds) {
  const s = Number(seconds);
  if (!Number.isFinite(s) || s < 0) return "";
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m${Math.round(s % 60)}s`;
  const h = Math.floor(s / 3600);
  const m = Math.round((s % 3600) / 60);
  return `${h}h${m}m`;
}

/** 优先用执行端给的 runtime_seconds（任务结束时算的），否则用 started_at_ts 客户端实时算。 */
function computeRuntimeSeconds(task) {
  const rt = Number(task?.runtime_seconds);
  if (Number.isFinite(rt) && rt > 0) return rt;
  const started = Number(task?.started_at_ts);
  if (Number.isFinite(started) && started > 0) {
    return Math.max(0, Date.now() / 1000 - started);
  }
  return NaN;
}

function formatRel(iso) {
  if (!iso) return "";
  try {
    const t = new Date(iso).getTime();
    if (!Number.isFinite(t)) return "";
    const diff = Math.max(0, (Date.now() - t) / 1000);
    if (diff < 60) return `${Math.floor(diff)}s 前`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m 前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h 前`;
    return new Date(iso).toLocaleString("zh-CN");
  } catch {
    return "";
  }
}

function taskStatusBadge(t) {
  const s = String(t?.status || "").toLowerCase();
  if (s === "running")
    return (
      <span className="executor-pill-task-status executor-pill-task-status--running">
        <Loader2 size={12} className="executor-pill-spin" aria-hidden="true" /> 运行中
      </span>
    );
  if (s === "exited") {
    const code = Number(t?.exit_code);
    if (Number.isFinite(code) && code !== 0) {
      return (
        <span className="executor-pill-task-status executor-pill-task-status--failed">
          <AlertCircle size={12} aria-hidden="true" /> 退出 {code}
        </span>
      );
    }
    return (
      <span className="executor-pill-task-status executor-pill-task-status--done">
        <CheckCircle2 size={12} aria-hidden="true" /> 已完成
      </span>
    );
  }
  if (s === "killed")
    return (
      <span className="executor-pill-task-status executor-pill-task-status--failed">
        <AlertCircle size={12} aria-hidden="true" /> 已终止
      </span>
    );
  return <span className="executor-pill-task-status">{s || "—"}</span>;
}

function DevicePanelContent({ data, error, loading, deviceIdFallback, onOpenTask }) {
  const runningCount = useMemo(() => {
    const tasks = Array.isArray(data?.tasks) ? data.tasks : [];
    return tasks.filter((t) => String(t?.status || "").toLowerCase() === "running").length;
  }, [data]);

  return (
    <>
      <div className="executor-pill-panel-header">
        <span
          className={`executor-pill-online-dot ${data?.online ? "is-online" : "is-offline"}`}
          aria-hidden="true"
        />
        <span className="executor-pill-device-name" title={deviceIdFallback}>
          {data?.device_name || deviceIdFallback || "执行端"}
        </span>
        <span className="executor-pill-online-text">
          {data == null ? (loading ? "加载中…" : "—") : data.online ? "在线" : "离线"}
        </span>
      </div>
      {error ? (
        <div className="executor-pill-error">读取失败：{error}</div>
      ) : data?.ok === false ? (
        <div className="executor-pill-error">读取失败：{data.error || "未知错误"}</div>
      ) : null}
      <div className="executor-pill-tasks-header">
        <span>正在跑的后台任务</span>
        <span className="executor-pill-tasks-count">{runningCount}</span>
      </div>
      {Array.isArray(data?.tasks) && data.tasks.length > 0 ? (
        <ul className="executor-pill-task-list">
          {data.tasks.map((t) => {
            const desc = String(t?.description || t?.command || "").trim() || "(无描述)";
            const tid = String(t?.task_id || "").slice(0, 8);
            const rt = formatRuntime(computeRuntimeSeconds(t));
            const started = formatRel(t?.started_at);
            return (
              <li
                key={t?.task_id || desc}
                className="executor-pill-task-item executor-pill-task-item--clickable"
                role="button"
                tabIndex={0}
                title="点击查看任务详情与最近输出"
                onClick={() => onOpenTask?.(t)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onOpenTask?.(t);
                  }
                }}
              >
                <div className="executor-pill-task-desc">{desc}</div>
                <div className="executor-pill-task-meta">
                  {taskStatusBadge(t)}
                  {rt ? <span>已跑 {rt}</span> : null}
                  {started && !rt ? <span>启动 {started}</span> : null}
                  {tid ? <span className="executor-pill-task-id">{tid}</span> : null}
                </div>
              </li>
            );
          })}
        </ul>
      ) : (
        <div className="executor-pill-tasks-empty">
          {data?.online === false ? "执行端离线" : loading ? "加载中…" : "暂无运行中的后台任务"}
        </div>
      )}
      {data?.fetched_at ? (
        <div className="executor-pill-footer">
          自动刷新中 · 最近更新 {formatRel(data.fetched_at)}
        </div>
      ) : null}
    </>
  );
}

/**
 * 输入框底部右侧"本对话用过的执行端"小图标 + hover 卡片。
 * 多设备时 hover 卡片头部加 tab 切换；每个 tab 拉自己那台 device 的 local_task_list。
 */
export default function ComposerExecutorPill({ deviceIds, getAuthHeaders }) {
  const ids = useMemo(
    () => (Array.isArray(deviceIds) ? deviceIds.filter((x) => typeof x === "string" && x.trim()) : []),
    [deviceIds],
  );
  const [hovering, setHovering] = useState(false);
  const [activeIdx, setActiveIdx] = useState(0);
  const [stateByDev, setStateByDev] = useState({}); // device_id → { data, error, loading }
  const [detailTask, setDetailTask] = useState(null); // { deviceId, deviceName, task }
  const abortByDevRef = useRef({});
  const refreshTimerRef = useRef(null);

  const activeDevice = ids[Math.min(activeIdx, Math.max(0, ids.length - 1))] || "";

  const fetchOnce = useCallback(
    async (devId) => {
      if (!devId) return;
      if (abortByDevRef.current[devId]) {
        try { abortByDevRef.current[devId].abort(); } catch { /* ignore */ }
      }
      const ac = new AbortController();
      abortByDevRef.current[devId] = ac;
      const t0 = window.setTimeout(() => ac.abort(), FETCH_TIMEOUT_MS);
      setStateByDev((m) => ({ ...m, [devId]: { ...(m[devId] || {}), loading: true } }));
      try {
        const auth = typeof getAuthHeaders === "function" ? getAuthHeaders() : {};
        const resp = await fetch(
          `/api/local_executor/${encodeURIComponent(devId)}/bg_tasks?running_only=true`,
          { headers: auth, signal: ac.signal },
        );
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const json = await resp.json();
        setStateByDev((m) => ({ ...m, [devId]: { data: json, error: null, loading: false } }));
      } catch (e) {
        if (e?.name !== "AbortError") {
          setStateByDev((m) => ({
            ...m,
            [devId]: { ...(m[devId] || {}), error: String(e?.message || e || "fetch failed"), loading: false },
          }));
        }
      } finally {
        window.clearTimeout(t0);
      }
    },
    [getAuthHeaders],
  );

  // hover 打开 → 拉当前 tab 那台 device；切 tab 时即时拉一次；4s 轮询当前 tab。
  useEffect(() => {
    if (!hovering || !activeDevice) {
      if (refreshTimerRef.current) {
        window.clearInterval(refreshTimerRef.current);
        refreshTimerRef.current = null;
      }
      return undefined;
    }
    fetchOnce(activeDevice);
    refreshTimerRef.current = window.setInterval(() => fetchOnce(activeDevice), REFRESH_INTERVAL_MS);
    return () => {
      if (refreshTimerRef.current) {
        window.clearInterval(refreshTimerRef.current);
        refreshTimerRef.current = null;
      }
    };
  }, [hovering, activeDevice, fetchOnce]);

  useEffect(() => () => {
    Object.values(abortByDevRef.current).forEach((ac) => {
      try { ac.abort(); } catch { /* ignore */ }
    });
  }, []);

  if (ids.length === 0) return null;

  // 触发器顶上的脉冲点：任一设备有 running 任务就亮（数据未加载时无）。
  const anyRunning = Object.values(stateByDev).some((s) => {
    const tasks = Array.isArray(s?.data?.tasks) ? s.data.tasks : [];
    return tasks.some((t) => String(t?.status || "").toLowerCase() === "running");
  });

  const activeState = stateByDev[activeDevice] || {};
  const activeData = activeState.data || null;

  const panel = (
    <div
      className="executor-pill-panel"
      onMouseEnter={() => setHovering(true)}
      onMouseLeave={() => setHovering(false)}
    >
      {ids.length > 1 ? (
        <div className="executor-pill-tabs" role="tablist">
          {ids.map((did, i) => {
            const s = stateByDev[did];
            const name = s?.data?.device_name || did;
            const online = s?.data?.online;
            return (
              <button
                key={did}
                type="button"
                role="tab"
                aria-selected={i === activeIdx}
                className={`executor-pill-tab${i === activeIdx ? " is-active" : ""}`}
                onClick={() => setActiveIdx(i)}
                title={did}
              >
                <span
                  className={`executor-pill-online-dot ${
                    online === false ? "is-offline" : online === true ? "is-online" : "is-unknown"
                  }`}
                  aria-hidden="true"
                />
                <span className="executor-pill-tab-name">{name}</span>
              </button>
            );
          })}
        </div>
      ) : null}
      <DevicePanelContent
        data={activeData}
        error={activeState.error}
        loading={!!activeState.loading}
        deviceIdFallback={activeDevice}
        onOpenTask={(t) =>
          setDetailTask({
            deviceId: activeDevice,
            deviceName: activeData?.device_name || activeDevice,
            task: t,
          })
        }
      />
    </div>
  );

  const fetchTaskDetail = useCallback(
    async (devId, taskId) => {
      const auth = typeof getAuthHeaders === "function" ? getAuthHeaders() : {};
      const resp = await fetch(
        `/api/local_executor/${encodeURIComponent(devId)}/bg_tasks/${encodeURIComponent(taskId)}?tail_bytes=16384`,
        { headers: auth },
      );
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      return resp.json();
    },
    [getAuthHeaders],
  );

  return (
    <span
      className="composer-executor-pill-wrap"
      onMouseEnter={() => setHovering(true)}
      onMouseLeave={() => setHovering(false)}
    >
      <UsageHoverTooltip
        content={panel}
        placement="above"
        align="end"
        panelClassName="executor-pill-tooltip-panel"
        showDelayMs={120}
      >
        <span
          className="composer-executor-pill"
          title={ids.length === 1 ? "本对话使用过的执行端" : `本对话用过 ${ids.length} 台执行端`}
        >
          <Monitor size={14} aria-hidden="true" />
          {ids.length > 1 ? (
            <span className="composer-executor-pill-count">{ids.length}</span>
          ) : null}
          {anyRunning ? (
            <span
              className="composer-executor-pill-running-dot"
              aria-label="有任务运行中"
            />
          ) : null}
        </span>
      </UsageHoverTooltip>
      <ExecutorTaskDetailModal
        open={!!detailTask}
        deviceId={detailTask?.deviceId || ""}
        deviceName={detailTask?.deviceName || ""}
        task={detailTask?.task || null}
        fetchDetail={fetchTaskDetail}
        onClose={() => setDetailTask(null)}
      />
    </span>
  );
}

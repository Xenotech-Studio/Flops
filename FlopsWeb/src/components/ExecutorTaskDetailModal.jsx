import React, { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Loader2, CheckCircle2, AlertCircle, Monitor } from "lucide-react";
import { useDisplaySettings } from "../context/DisplaySettingsContext.jsx";
import { formatUserDateTime } from "../utils/userTime.js";
import "./ExecutorTaskDetailModal.css";

const POLL_INTERVAL_MS = 3000;

function formatRuntime(seconds) {
  const s = Number(seconds);
  if (!Number.isFinite(s) || s < 0) return "";
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m${Math.round(s % 60)}s`;
  const h = Math.floor(s / 3600);
  const m = Math.round((s % 3600) / 60);
  return `${h}h${m}m`;
}

function computeRuntimeSeconds(task) {
  const rt = Number(task?.runtime_seconds);
  if (Number.isFinite(rt) && rt > 0) return rt;
  const started = Number(task?.started_at_ts);
  if (Number.isFinite(started) && started > 0) {
    return Math.max(0, Date.now() / 1000 - started);
  }
  return NaN;
}

function formatBytes(n) {
  const v = Number(n);
  if (!Number.isFinite(v) || v < 0) return "";
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  return `${(v / (1024 * 1024)).toFixed(1)} MB`;
}

function statusBadge(task) {
  const s = String(task?.status || "").toLowerCase();
  if (s === "running")
    return (
      <span className="exec-task-detail-status exec-task-detail-status--running">
        <Loader2 size={13} className="exec-task-detail-spin" aria-hidden="true" /> 运行中
      </span>
    );
  if (s === "exited") {
    const code = Number(task?.exit_code);
    if (Number.isFinite(code) && code !== 0) {
      return (
        <span className="exec-task-detail-status exec-task-detail-status--failed">
          <AlertCircle size={13} aria-hidden="true" /> 退出 {code}
        </span>
      );
    }
    return (
      <span className="exec-task-detail-status exec-task-detail-status--done">
        <CheckCircle2 size={13} aria-hidden="true" /> 已完成
      </span>
    );
  }
  if (s === "killed")
    return (
      <span className="exec-task-detail-status exec-task-detail-status--failed">
        <AlertCircle size={13} aria-hidden="true" /> 已终止
      </span>
    );
  return <span className="exec-task-detail-status">{s || "—"}</span>;
}

/**
 * 后台任务详情弹窗：顶部备注 + 所在执行端，正文指令/目录/时间等元信息 + 最近输出（日志尾部）。
 * 任务 running 时每 3s 轮询刷新；传输层由宿主经 fetchDetail(deviceId, taskId) 注入
 * （Web 直接 fetch /api，Desktop 走 coreApi 代理），组件本身两端同源。
 */
export default function ExecutorTaskDetailModal({
  open,
  deviceId,
  deviceName,
  task: initialTask,
  fetchDetail,
  onClose,
}) {
  const { timeZone } = useDisplaySettings();
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);
  const logRef = useRef(null);
  const stickBottomRef = useRef(true);
  const timerRef = useRef(null);

  const task = (data && data.task) || initialTask || null;
  const status = String(task?.status || "").toLowerCase();
  const logTail = typeof task?.log_tail === "string" ? task.log_tail : null;
  const logSupported = data ? data.log_tail_supported !== false : true;

  // 只显示最后 3 行；前面还有内容时首行用 … 表示已截断（共最多 4 行）。
  const logDisplay = (() => {
    if (logTail == null || logTail === "") return logTail;
    const lines = logTail.replace(/\s+$/, "").split("\n");
    const lastThree = lines.slice(-3);
    return lines.length > 3 ? ["…", ...lastThree].join("\n") : lastThree.join("\n");
  })();

  const refresh = useCallback(async () => {
    if (typeof fetchDetail !== "function" || !deviceId || !initialTask?.task_id) return;
    setLoading(true);
    try {
      const json = await fetchDetail(deviceId, initialTask.task_id);
      if (json && json.task) {
        setData(json);
        setError(null);
      } else {
        if (json) setData(json);
        setError(String(json?.error || "任务信息不可用"));
      }
    } catch (e) {
      setError(String(e?.message || e || "fetch failed"));
    } finally {
      setLoading(false);
    }
  }, [fetchDetail, deviceId, initialTask?.task_id]);

  // 打开即拉一次；running 期间 3s 轮询，结束后停。
  useEffect(() => {
    if (!open) return undefined;
    setData(null);
    setError(null);
    stickBottomRef.current = true;
    refresh();
    return () => {
      if (timerRef.current) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };
  }, [open, refresh]);

  useEffect(() => {
    if (!open) return undefined;
    const fetchedStatus = String(data?.task?.status || "").toLowerCase();
    if (data && fetchedStatus && fetchedStatus !== "running") return undefined;
    timerRef.current = window.setTimeout(() => refresh(), POLL_INTERVAL_MS);
    return () => {
      if (timerRef.current) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };
  }, [open, data, refresh]);

  // 输出区贴底跟随：用户没往上翻时新输出自动滚到底。
  useEffect(() => {
    const el = logRef.current;
    if (!el || !stickBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [logTail]);

  useEffect(() => {
    if (!open) return undefined;
    const onKey = (e) => {
      if (e.key === "Escape") onClose?.();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open || !initialTask) return null;

  const title = String(task?.description || "").trim() || "(无备注)";
  const rt = formatRuntime(computeRuntimeSeconds(task));
  const resolvedDeviceName = data?.device_name || deviceName || deviceId || "";

  const onLogScroll = () => {
    const el = logRef.current;
    if (!el) return;
    stickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
  };

  // 经 portal 渲染到 body：避免被 composer / UsageHoverTooltip 的 stacking context 困住而盖不住对话 tab 栏。
  return createPortal(
    <div className="exec-task-detail-backdrop" role="presentation" onClick={() => onClose?.()}>
      <div
        className="exec-task-detail-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="exec-task-detail-title"
        onClick={(e) => e.stopPropagation()}
      >
        <header className="exec-task-detail-header">
          <div className="exec-task-detail-header-main">
            <h2 id="exec-task-detail-title" title={title}>
              {title}
            </h2>
            <div className="exec-task-detail-subtitle">
              <span className="exec-task-detail-device" title={deviceId}>
                <Monitor size={13} aria-hidden="true" />
                {resolvedDeviceName}
                {data ? (data.online ? "" : "（离线）") : ""}
              </span>
              {statusBadge(task)}
              {rt ? <span className="exec-task-detail-runtime">已跑 {rt}</span> : null}
            </div>
          </div>
          <button
            type="button"
            className="exec-task-detail-close"
            onClick={() => onClose?.()}
            aria-label="关闭"
          >
            ×
          </button>
        </header>
        <div className="exec-task-detail-body">
          {error && logSupported ? (
            <div className="exec-task-detail-error">读取失败：{error}</div>
          ) : null}
          <dl className="exec-task-detail-fields">
            <dt>指令</dt>
            <dd>
              <code className="exec-task-detail-mono">{String(task?.command || "") || "—"}</code>
            </dd>
            <dt>目录</dt>
            <dd>
              <code className="exec-task-detail-mono">{String(task?.cwd || "") || "—"}</code>
            </dd>
            <dt>启动</dt>
            <dd>{formatUserDateTime(task?.started_at, timeZone) || "—"}</dd>
            {task?.ended_at ? (
              <>
                <dt>结束</dt>
                <dd>{formatUserDateTime(task.ended_at, timeZone)}</dd>
              </>
            ) : null}
            <dt>任务 ID</dt>
            <dd>
              <code className="exec-task-detail-mono">{String(task?.task_id || "") || "—"}</code>
            </dd>
          </dl>
          <div className="exec-task-detail-log-header">
            <span>最近输出</span>
            <span className="exec-task-detail-log-meta">
              {task?.log_size_bytes != null ? `日志 ${formatBytes(task.log_size_bytes)}` : ""}
              {task?.log_tail_truncated ? "（仅显示尾部）" : ""}
            </span>
          </div>
          {logSupported ? (
            <pre className="exec-task-detail-log" ref={logRef} onScroll={onLogScroll}>
              {logTail != null && logTail !== ""
                ? logDisplay
                : data
                  ? "（暂无输出）"
                  : "加载中…"}
            </pre>
          ) : (
            <div className="exec-task-detail-log-unsupported">
              这台执行端的版本较旧，暂不支持查看运行中输出；升级执行端后可用。
            </div>
          )}
        </div>
      </div>
    </div>,
    document.body,
  );
}

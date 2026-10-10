import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import './Downloads.css';
import ThemeToggleButton from '../components/ThemeToggleButton.jsx';

const API_RN_DESKTOP_RELEASES = '/api/resource-node-update/releases';
const API_RN_CLI_INFO = '/api/resource-node-cli/info';

function normalizeList(v) {
  return Array.isArray(v) ? v : [];
}

function safeEncodePathSegment(s) {
  return encodeURIComponent(String(s ?? '')).replace(/%2F/g, '/');
}

function fmtBytes(n) {
  const x = typeof n === 'number' ? n : parseFloat(String(n || '0'));
  if (!Number.isFinite(x) || x <= 0) return '—';
  if (x >= 1024 * 1024 * 1024) return (x / (1024 * 1024 * 1024)).toFixed(2) + ' GB';
  if (x >= 1024 * 1024) return (x / (1024 * 1024)).toFixed(1) + ' MB';
  if (x >= 1024) return (x / 1024).toFixed(1) + ' KB';
  return String(Math.round(x)) + ' B';
}

function pickFirst(arr) {
  const list = normalizeList(arr);
  return list.length > 0 ? list[0] : null;
}

export default function DownloadFrn() {
  const navigate = useNavigate();
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState('');

  const [rnDesktopWin, setRnDesktopWin] = useState(null);
  const [rnDesktopMac, setRnDesktopMac] = useState(null);
  const [rnCliInfo, setRnCliInfo] = useState(null);

  const [copiedKey, setCopiedKey] = useState('');
  const [toast, setToast] = useState({ open: false, text: '' });

  const copyText = useCallback(async (key, text) => {
    try {
      await navigator.clipboard.writeText(String(text ?? ''));
      setCopiedKey(key);
      setToast({ open: true, text: '已复制到剪贴板' });
      setTimeout(() => setCopiedKey(''), 1200);
      setTimeout(() => setToast({ open: false, text: '' }), 1200);
    } catch {
      setCopiedKey('');
      setToast({ open: true, text: '复制失败（无权限）' });
      setTimeout(() => setToast({ open: false, text: '' }), 1600);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setErr('');
    (async () => {
      try {
        const [rnWinRes, rnMacRes, rnCliRes] = await Promise.allSettled([
          fetch(`${API_RN_DESKTOP_RELEASES}?platform=win32`).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
          fetch(`${API_RN_DESKTOP_RELEASES}?platform=darwin`).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
          fetch(API_RN_CLI_INFO).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
        ]);

        if (cancelled) return;

        const rnWin = rnWinRes.status === 'fulfilled' && rnWinRes.value.ok ? pickFirst(rnWinRes.value.j) : null;
        const rnMac = rnMacRes.status === 'fulfilled' && rnMacRes.value.ok ? pickFirst(rnMacRes.value.j) : null;
        const rnCli = rnCliRes.status === 'fulfilled' && rnCliRes.value.ok ? rnCliRes.value.j : null;

        setRnDesktopWin(rnWin);
        setRnDesktopMac(rnMac);
        setRnCliInfo(rnCli);

        if (!rnWin && !rnMac && !rnCli) {
          setErr('暂无可用下载（可能尚未在后台发布，或服务端未启用资源节点分发接口）。');
        }
      } catch (e) {
        if (!cancelled) setErr(e?.message || String(e));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, []);

  const rnDesktopWinDownload = useMemo(() => {
    const fn = rnDesktopWin?.filename;
    if (!fn) return null;
    return `/api/resource-node-update/${safeEncodePathSegment(fn)}`;
  }, [rnDesktopWin]);

  const rnDesktopMacDownload = useMemo(() => {
    const fn = rnDesktopMac?.filename_dmg || rnDesktopMac?.filename;
    if (!fn) return null;
    return `/api/resource-node-update/${safeEncodePathSegment(fn)}`;
  }, [rnDesktopMac]);

  const rnCliInstallOneLiner = rnCliInfo?.install_shell_one_liner || '';
  const rnCliPublished = normalizeList(rnCliInfo?.published);

  return (
    <div className="downloads-page">
      {toast.open ? (
        <div className="downloads-toast" role="status" aria-live="polite">
          {toast.text}
        </div>
      ) : null}
      <div className="downloads-topbar">
        <button type="button" className="downloads-back" onClick={() => navigate('/download')}>
          ← 下载总览
        </button>
        <button type="button" className="downloads-back" onClick={() => navigate('/')}>
          返回对话
        </button>
        <div className="downloads-topbar-spacer" />
        <ThemeToggleButton />
      </div>

      <div className="downloads-hero">
        <div className="downloads-hero-badge">Resource Node</div>
        <h1 className="downloads-title">FlopsResourceNode（FRN）</h1>
        <p className="downloads-subtitle">
          在本机运行 Ollama 等资源，通过安全隧道提供给 Flops 云端 Agent 使用。以下为专用说明与安装包下载；亦可在「下载总览」页查看其他客户端。
        </p>
      </div>

      {loading ? (
        <div className="downloads-grid downloads-grid--stack">
          <div className="downloads-card skeleton" />
          <div className="downloads-card skeleton" />
          <div className="downloads-card skeleton" />
        </div>
      ) : null}

      {!loading && err ? <div className="downloads-error">{err}</div> : null}

      {!loading ? (
        <div className="downloads-grid downloads-grid--stack">
          <div className="downloads-card">
            <div className="downloads-card-head">
              <div>
                <div className="downloads-card-kicker">Guide</div>
                <div className="downloads-card-title">是什么、怎么用</div>
              </div>
              <div className="downloads-card-tag">说明</div>
            </div>
            <ul className="download-frn-list">
              <li>
                <strong>定位</strong>：轻量桌面壳或 headless 进程，负责连接本机 Ollama、维护与 Flops 的 WebSocket 隧道，并提供本地 HTTP 控制面（健康检查、状态等）。
              </li>
              <li>
                <strong>桌面版</strong>：安装后托盘常驻；关闭窗口通常仅隐藏，不退出后台服务。应用内更新走与 FlopsDesktop 类似的通道。
              </li>
              <li>
                <strong>命令行（headless）</strong>：一键安装脚本会在 <code>~/.local/bin/frn</code> 放置入口；该包主要携带已打包的内核，用于无界面机器上长期运行。若需完整交互式 CLI（REPL），请使用开发仓库中的 <code>yarn cli</code>（需本机 Python）。
              </li>
              <li>
                <strong>网络</strong>：确保本机可访问 Flops 站点与（默认）<code>127.0.0.1:11434</code> 上的 Ollama；防火墙需允许出站 WSS。
              </li>
            </ul>
            <div className="downloads-footnote">
              接口前缀：<code>/api/resource-node-update</code>（桌面分发）、<code>/api/resource-node-cli</code>（headless 安装信息与包）。
            </div>
          </div>

          <div className="downloads-card downloads-card--desktop">
            <div className="downloads-card-head">
              <div>
                <div className="downloads-card-kicker">Desktop</div>
                <div className="downloads-card-title">FlopsResourceNode 安装包</div>
              </div>
              <div className="downloads-card-tag">自动更新</div>
            </div>

            <div className="downloads-split">
              <div className="downloads-split-col">
                <div className="downloads-platform">Windows</div>
                <div className="downloads-meta">
                  <span className="downloads-meta-item">版本：{rnDesktopWin?.version || '—'}</span>
                  <span className="downloads-meta-item">大小：{fmtBytes(rnDesktopWin?.size)}</span>
                </div>
                {rnDesktopWinDownload ? (
                  <a className="downloads-primary" href={rnDesktopWinDownload}>
                    下载 Windows 安装包
                  </a>
                ) : (
                  <div className="downloads-muted">暂无已发布 Windows 包</div>
                )}
              </div>

              <div className="downloads-split-col">
                <div className="downloads-platform">macOS</div>
                <div className="downloads-meta">
                  <span className="downloads-meta-item">版本：{rnDesktopMac?.version || '—'}</span>
                  <span className="downloads-meta-item">大小：{fmtBytes(rnDesktopMac?.size)}</span>
                </div>
                {rnDesktopMacDownload ? (
                  <a className="downloads-primary" href={rnDesktopMacDownload}>
                    下载 macOS 安装包（DMG）
                  </a>
                ) : (
                  <div className="downloads-muted">暂无已发布 macOS 包</div>
                )}
              </div>
            </div>

            <div className="downloads-footnote">
              macOS：网页提供 DMG；应用内自动更新使用 ZIP。需在管理后台「资源节点桌面」发布对应版本后此处才会出现下载。
            </div>
          </div>

          <div className="downloads-card downloads-card--cli">
            <div className="downloads-card-head">
              <div>
                <div className="downloads-card-kicker">Headless</div>
                <div className="downloads-card-title">命令行安装与压缩包</div>
              </div>
              <div className="downloads-card-tag">Linux / macOS</div>
            </div>

            <div className="downloads-block">
              <div className="downloads-block-title">一键安装</div>
              {rnCliInstallOneLiner ? (
                <>
                  <div className="downloads-snippet-wrap">
                    <pre className="downloads-snippet">{rnCliInstallOneLiner}</pre>
                    <button
                      type="button"
                      className="downloads-snippet-copy"
                      onClick={() => copyText('rn-cli-install', rnCliInstallOneLiner)}
                      aria-label="复制安装命令"
                      title={copiedKey === 'rn-cli-install' ? '已复制' : '复制命令'}
                    >
                      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                        <path
                          d="M9 9h10v10H9V9Z"
                          stroke="currentColor"
                          strokeWidth="1.8"
                          strokeLinejoin="round"
                        />
                        <path
                          d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"
                          stroke="currentColor"
                          strokeWidth="1.8"
                          strokeLinecap="round"
                        />
                      </svg>
                    </button>
                  </div>
                  <div className="downloads-actions">
                    <button
                      type="button"
                      className="downloads-secondary"
                      onClick={() => copyText('rn-cli-install', rnCliInstallOneLiner)}
                    >
                      {copiedKey === 'rn-cli-install' ? '已复制' : '复制命令'}
                    </button>
                    <a className="downloads-secondary" href="/api/resource-node-cli/install" target="_blank" rel="noreferrer">
                      查看安装脚本
                    </a>
                  </div>
                </>
              ) : (
                <div className="downloads-muted">暂无 CLI 安装信息（请管理员在后台上传并发布 headless 包）</div>
              )}
            </div>

            <div className="downloads-block">
              <div className="downloads-block-title">可下载的已发布包</div>
              {rnCliPublished.length > 0 ? (
                <div className="downloads-table">
                  {rnCliPublished.map((row) => {
                    const key = `rn-${row.version}-${row.variant}`;
                    const dl = `/api/resource-node-cli/latest/${safeEncodePathSegment(row.variant)}`;
                    const meta = `${row.variant} · ${row.archive_ext || '—'} · ${row.version || '—'}`;
                    return (
                      <div key={key} className="downloads-row">
                        <div className="downloads-row-main">
                          <div className="downloads-row-title">{row.variant}</div>
                          <div className="downloads-row-sub">{meta}</div>
                        </div>
                        <div className="downloads-row-actions">
                          <a className="downloads-tertiary" href={dl}>
                            下载
                          </a>
                        </div>
                      </div>
                    );
                  })}
                </div>
              ) : (
                <div className="downloads-muted">暂无已发布 headless 压缩包</div>
              )}
            </div>

            {rnCliInfo?.note ? <div className="downloads-footnote">{rnCliInfo.note}</div> : null}
          </div>
        </div>
      ) : null}
    </div>
  );
}

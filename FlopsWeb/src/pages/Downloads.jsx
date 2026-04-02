import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import './Downloads.css';

const API_DESKTOP_RELEASES = '/api/desktop-update/releases';
const API_ANDROID_LATEST = '/api/android-update/latest';
const API_CLI_INFO = '/api/cli/info';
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

export default function Downloads() {
  const navigate = useNavigate();
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState('');

  const [desktopWin, setDesktopWin] = useState(null);
  const [desktopMac, setDesktopMac] = useState(null);
  const [androidLatest, setAndroidLatest] = useState(null);
  const [cliInfo, setCliInfo] = useState(null);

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
        const [winRes, macRes, androidRes, cliRes] = await Promise.allSettled([
          fetch(`${API_DESKTOP_RELEASES}?platform=win32`).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
          fetch(`${API_DESKTOP_RELEASES}?platform=darwin`).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
          fetch(API_ANDROID_LATEST).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
          fetch(API_CLI_INFO).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
        ]);

        if (cancelled) return;

        const win = winRes.status === 'fulfilled' && winRes.value.ok ? pickFirst(winRes.value.j) : null;
        const mac = macRes.status === 'fulfilled' && macRes.value.ok ? pickFirst(macRes.value.j) : null;
        const and = androidRes.status === 'fulfilled' && androidRes.value.ok ? androidRes.value.j : null;
        const cli = cliRes.status === 'fulfilled' && cliRes.value.ok ? cliRes.value.j : null;
        setDesktopWin(win);
        setDesktopMac(mac);
        setAndroidLatest(and);
        setCliInfo(cli);

        if (!win && !mac && !and && !cli) {
          setErr('暂无可用下载（可能尚未发布，或服务端未启用分发接口）。');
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

  const desktopWinDownload = useMemo(() => {
    const fn = desktopWin?.filename;
    if (!fn) return null;
    return `/api/desktop-update/${safeEncodePathSegment(fn)}`;
  }, [desktopWin]);

  const desktopMacDownload = useMemo(() => {
    const fn = desktopMac?.filename_dmg || desktopMac?.filename;
    if (!fn) return null;
    return `/api/desktop-update/${safeEncodePathSegment(fn)}`;
  }, [desktopMac]);

  const androidDownload = useMemo(() => {
    const fn = androidLatest?.filename;
    if (!fn) return null;
    return `/api/android-update/${safeEncodePathSegment(fn)}`;
  }, [androidLatest]);

  const cliInstallOneLiner = cliInfo?.install_shell_one_liner || '';
  const cliPublished = normalizeList(cliInfo?.published);

  return (
    <div className="downloads-page">
      {toast.open ? (
        <div className="downloads-toast" role="status" aria-live="polite">
          {toast.text}
        </div>
      ) : null}
      <div className="downloads-topbar">
        <button type="button" className="downloads-back" onClick={() => navigate('/')}>
          ← 返回对话
        </button>
        <div className="downloads-topbar-spacer" />
      </div>

      <div className="downloads-hero">
        <div className="downloads-hero-badge">Release Hub</div>
        <h1 className="downloads-title">下载</h1>
        <p className="downloads-subtitle">
          这里汇总了已发布的各平台下载与安装方式（Desktop / Android / CLI）。FlopsResourceNode（FRN）有{' '}
          <button type="button" className="downloads-inline-link" onClick={() => navigate('/download_frn')}>
            独立说明与下载页
          </button>
          。
        </p>
      </div>

      {loading ? (
        <div className="downloads-grid">
          <div className="downloads-card skeleton" />
          <div className="downloads-card skeleton" />
          <div className="downloads-card skeleton" />
          <div className="downloads-card skeleton" />
        </div>
      ) : null}

      {!loading && err ? <div className="downloads-error">{err}</div> : null}

      {!loading ? (
        <div className="downloads-grid">
          <div className="downloads-card downloads-card--desktop">
            <div className="downloads-card-head">
              <div>
                <div className="downloads-card-kicker">Desktop</div>
                <div className="downloads-card-title">FlopsDesktop</div>
              </div>
              <div className="downloads-card-tag">自动更新</div>
            </div>

            <div className="downloads-split">
              <div className="downloads-split-col">
                <div className="downloads-platform">Windows</div>
                <div className="downloads-meta">
                  <span className="downloads-meta-item">版本：{desktopWin?.version || '—'}</span>
                  <span className="downloads-meta-item">大小：{fmtBytes(desktopWin?.size)}</span>
                </div>
                {desktopWinDownload ? (
                  <a className="downloads-primary" href={desktopWinDownload}>
                    下载 Windows 安装包
                  </a>
                ) : (
                  <div className="downloads-muted">暂无已发布 Windows 包</div>
                )}
              </div>

              <div className="downloads-split-col">
                <div className="downloads-platform">macOS</div>
                <div className="downloads-meta">
                  <span className="downloads-meta-item">版本：{desktopMac?.version || '—'}</span>
                  <span className="downloads-meta-item">大小：{fmtBytes(desktopMac?.size)}</span>
                </div>
                {desktopMacDownload ? (
                  <a className="downloads-primary" href={desktopMacDownload}>
                    下载 macOS 安装包（DMG）
                  </a>
                ) : (
                  <div className="downloads-muted">暂无已发布 macOS 包</div>
                )}
              </div>
            </div>

            <div className="downloads-footnote">
              桌面端更新文件通过 <code>/api/desktop-update</code> 分发；macOS 以 DMG 供网页下载（应用内更新使用 ZIP）。
            </div>
          </div>

          <div className="downloads-card downloads-card--android">
            <div className="downloads-card-head">
              <div>
                <div className="downloads-card-kicker">Android</div>
                <div className="downloads-card-title">FlopsMobile</div>
              </div>
              <div className="downloads-card-tag">APK 分发</div>
            </div>

            <div className="downloads-meta">
              <span className="downloads-meta-item">最新版本：{androidLatest?.version || '—'}</span>
              <span className="downloads-meta-item">大小：{fmtBytes(androidLatest?.size)}</span>
            </div>

            {androidDownload ? (
              <a className="downloads-primary" href={androidDownload}>
                下载 APK
              </a>
            ) : (
              <div className="downloads-muted">暂无已发布 Android 包</div>
            )}

            <div className="downloads-footnote">
              Android 分发通过 <code>/api/android-update</code>；若浏览器阻止下载，请改用系统下载器或复制链接。
            </div>
          </div>

          <div className="downloads-card downloads-card--cli">
            <div className="downloads-card-head">
              <div>
                <div className="downloads-card-kicker">CLI</div>
                <div className="downloads-card-title">Flops Headless</div>
              </div>
              <div className="downloads-card-tag">命令行安装</div>
            </div>

            <div className="downloads-block">
              <div className="downloads-block-title">一键安装（Linux / macOS）</div>
              {cliInstallOneLiner ? (
                <>
                  <div className="downloads-snippet-wrap">
                    <pre className="downloads-snippet">{cliInstallOneLiner}</pre>
                    <button
                      type="button"
                      className="downloads-snippet-copy"
                      onClick={() => copyText('cli-install', cliInstallOneLiner)}
                      aria-label="复制安装命令"
                      title={copiedKey === 'cli-install' ? '已复制' : '复制命令'}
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
                      onClick={() => copyText('cli-install', cliInstallOneLiner)}
                    >
                      {copiedKey === 'cli-install' ? '已复制' : '复制命令'}
                    </button>
                    <a className="downloads-secondary" href="/api/cli/install" target="_blank" rel="noreferrer">
                      查看安装脚本
                    </a>
                  </div>
                </>
              ) : (
                <div className="downloads-muted">暂无 CLI 安装信息</div>
              )}
            </div>

            <div className="downloads-block">
              <div className="downloads-block-title">可下载的已发布包</div>
              {cliPublished.length > 0 ? (
                <div className="downloads-table">
                  {cliPublished.map((row) => {
                    const key = `${row.version}-${row.variant}`;
                    const dl = `/api/cli/latest/${safeEncodePathSegment(row.variant)}`;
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
                <div className="downloads-muted">暂无已发布 CLI 包</div>
              )}
            </div>

            {cliInfo?.note ? <div className="downloads-footnote">{cliInfo.note}</div> : null}
          </div>

          <div className="downloads-card downloads-card--frn-teaser">
            <div className="downloads-card-head">
              <div>
                <div className="downloads-card-kicker">Resource Node</div>
                <div className="downloads-card-title">FlopsResourceNode（FRN）</div>
              </div>
              <div className="downloads-card-tag">专页</div>
            </div>
            <p className="downloads-muted" style={{ marginTop: 0, marginBottom: 12, maxWidth: '72ch' }}>
              本机 Ollama 与 Flops 云端的资源节点：托盘桌面版与 headless 命令行安装、使用说明与下载已集中到独立页面。
            </p>
            <button type="button" className="downloads-primary" onClick={() => navigate('/download_frn')}>
              打开 FRN 说明与下载
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}


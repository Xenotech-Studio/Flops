import usePublicCopy from '../hooks/usePublicCopy.js';
import { DOWNLOADS_COPY } from '../i18n/publicCopy.js';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import './Downloads.css';
import PublicHeader from '../components/PublicHeader.jsx';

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
  const { t } = usePublicCopy(DOWNLOADS_COPY);
  const navigate = useNavigate();
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState('');

  const [desktopWin, setDesktopWin] = useState(null);
  const [desktopMacArm64, setDesktopMacArm64] = useState(null);
  const [desktopMacX64, setDesktopMacX64] = useState(null);
  const [androidLatest, setAndroidLatest] = useState(null);
  const [cliInfo, setCliInfo] = useState(null);
  const [cliChannel, setCliChannel] = useState('stable');
  // 按 UA 推默认 OS:Windows 显示 PS 命令,其余（Linux/macOS/未知）显示 bash 命令。
  const [cliOs, setCliOs] = useState(() => {
    if (typeof navigator === 'undefined') return 'unix';
    return String(navigator.userAgent || '').toLowerCase().includes('windows') ? 'windows' : 'unix';
  });

  const [copiedKey, setCopiedKey] = useState('');
  const [toast, setToast] = useState({ open: false, text: '' });

  const copyText = useCallback(async (key, text) => {
    try {
      await navigator.clipboard.writeText(String(text ?? ''));
      setCopiedKey(key);
      setToast({ open: true, text: t("已复制到剪贴板") });
      setTimeout(() => setCopiedKey(''), 1200);
      setTimeout(() => setToast({ open: false, text: '' }), 1200);
    } catch {
      setCopiedKey('');
      setToast({ open: true, text: t("复制失败（无权限）") });
      setTimeout(() => setToast({ open: false, text: '' }), 1600);
    }
  }, [t]);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setErr('');
    (async () => {
      try {
        const [winRes, macArmRes, macX64Res, androidRes, cliRes] = await Promise.allSettled([
          fetch(`${API_DESKTOP_RELEASES}?platform=win32`).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
          fetch(`${API_DESKTOP_RELEASES}?platform=darwin-arm64`).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
          fetch(`${API_DESKTOP_RELEASES}?platform=darwin-x64`).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
          fetch(API_ANDROID_LATEST).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
          fetch(API_CLI_INFO).then((r) => r.json().then((j) => ({ ok: r.ok, j, r }))),
        ]);

        if (cancelled) return;

        const win = winRes.status === 'fulfilled' && winRes.value.ok ? pickFirst(winRes.value.j) : null;
        const macArm =
          macArmRes.status === 'fulfilled' && macArmRes.value.ok ? pickFirst(macArmRes.value.j) : null;
        const macX64 =
          macX64Res.status === 'fulfilled' && macX64Res.value.ok ? pickFirst(macX64Res.value.j) : null;
        const and = androidRes.status === 'fulfilled' && androidRes.value.ok ? androidRes.value.j : null;
        const cli = cliRes.status === 'fulfilled' && cliRes.value.ok ? cliRes.value.j : null;

        setDesktopWin(win);
        setDesktopMacArm64(macArm);
        setDesktopMacX64(macX64);
        setAndroidLatest(and);
        setCliInfo(cli);

        if (!win && !macArm && !macX64 && !and && !cli) {
          setErr(t("暂无可用下载（可能尚未发布，或服务端未启用分发接口）。"));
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
  }, [t]);

  const desktopWinDownload = useMemo(() => {
    const fn = desktopWin?.filename;
    if (!fn) return null;
    return `/api/desktop-update/${safeEncodePathSegment(fn)}`;
  }, [desktopWin]);

  const desktopMacArm64Download = useMemo(() => {
    const fn = desktopMacArm64?.filename_dmg || desktopMacArm64?.filename;
    if (!fn) return null;
    return `/api/desktop-update/${safeEncodePathSegment(fn)}`;
  }, [desktopMacArm64]);

  const desktopMacX64Download = useMemo(() => {
    const fn = desktopMacX64?.filename_dmg || desktopMacX64?.filename;
    if (!fn) return null;
    return `/api/desktop-update/${safeEncodePathSegment(fn)}`;
  }, [desktopMacX64]);

  const androidDownload = useMemo(() => {
    const fn = androidLatest?.filename;
    if (!fn) return null;
    return `/api/android-update/${safeEncodePathSegment(fn)}`;
  }, [androidLatest]);

  const cliInstallOneLiner = cliInfo?.install_shell_one_liner || '';
  const cliInstallOneLinerBeta = cliInfo?.install_shell_one_liner_beta || '';
  const cliPwshOneLiner = cliInfo?.install_pwsh_one_liner || '';
  const cliPwshOneLinerBeta = cliInfo?.install_pwsh_one_liner_beta || '';
  // 按当前 OS 选 stable / beta 文案;空字符串表示当前 OS+channel 不可用（前端禁用按钮）。
  const cliCurrentStable = cliOs === 'windows' ? cliPwshOneLiner : cliInstallOneLiner;
  const cliCurrentBeta = cliOs === 'windows' ? cliPwshOneLinerBeta : cliInstallOneLinerBeta;
  // 用户选 beta 但当前 OS 没 beta（windows 没 windows-x64 beta、unix 没任意 beta）时,UI 回退 stable。
  const effectiveChannel = cliChannel === 'beta' && !cliCurrentBeta ? 'stable' : cliChannel;
  const cliCurrentSnippet = effectiveChannel === 'beta' ? cliCurrentBeta : cliCurrentStable;

  return (
    <div className="downloads-page">
      <PublicHeader />
      {toast.open ? (
        <div className="downloads-toast" role="status" aria-live="polite">
          {toast.text}
        </div>
      ) : null}
      <div className="downloads-topbar">
        <button type="button" className="downloads-back" onClick={() => navigate('/')}>{t("← 返回对话")}</button>
        <div className="downloads-topbar-spacer" />

      </div>

      <div className="downloads-hero">
        <div className="downloads-hero-badge">Release Hub</div>
        <h1 className="downloads-title">{t("下载")}</h1>
        <p className="downloads-subtitle">{t("这里汇总了已发布的各平台下载与安装方式（Desktop / Android / CLI）。")}</p>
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
              <div className="downloads-card-tag">{t("自动更新")}</div>
            </div>

            <div className="downloads-split">
              <div className="downloads-split-col">
                <div className="downloads-platform">Windows</div>
                <div className="downloads-meta">
                  <span className="downloads-meta-item">{t("版本：")}{desktopWin?.version || '—'}</span>
                  <span className="downloads-meta-item">{t("大小：")}{fmtBytes(desktopWin?.size)}</span>
                </div>
                {desktopWinDownload ? (
                  <a className="downloads-primary" href={desktopWinDownload}>{t("下载 Windows 安装包")}</a>
                ) : (
                  <div className="downloads-muted">{t("暂无已发布 Windows 包")}</div>
                )}
              </div>

              <div className="downloads-split-col">
                <div className="downloads-platform">{t("macOS（Apple 芯片）")}</div>
                <div className="downloads-meta">
                  <span className="downloads-meta-item">{t("版本：")}{desktopMacArm64?.version || '—'}</span>
                  <span className="downloads-meta-item">{t("大小：")}{fmtBytes(desktopMacArm64?.size)}</span>
                </div>
                {desktopMacArm64Download ? (
                  <a className="downloads-primary" href={desktopMacArm64Download}>{t("下载 DMG")}</a>
                ) : (
                  <div className="downloads-muted">{t("暂无已发布 Apple 芯片包")}</div>
                )}
              </div>

              <div className="downloads-split-col">
                <div className="downloads-platform">macOS（Intel）</div>
                <div className="downloads-meta">
                  <span className="downloads-meta-item">{t("版本：")}{desktopMacX64?.version || '—'}</span>
                  <span className="downloads-meta-item">{t("大小：")}{fmtBytes(desktopMacX64?.size)}</span>
                </div>
                {desktopMacX64Download ? (
                  <a className="downloads-primary" href={desktopMacX64Download}>{t("下载 DMG")}</a>
                ) : (
                  <div className="downloads-muted">{t("暂无已发布 Intel 包")}</div>
                )}
              </div>
            </div>

            <div className="downloads-footnote">{t("桌面端通过")}<code>/api/desktop-update</code>{t("分发；Apple 芯片与 Intel 分开发布记录（")}<code>darwin-arm64</code> /{' '}
              <code>darwin-x64</code>{t("）。网页下载为 DMG，应用内更新使用 ZIP。")}</div>
          </div>

          <div className="downloads-card downloads-card--android">
            <div className="downloads-card-head">
              <div>
                <div className="downloads-card-kicker">Android</div>
                <div className="downloads-card-title">FlopsMobile</div>
              </div>
              <div className="downloads-card-tag">{t("APK 分发")}</div>
            </div>

            <div className="downloads-meta">
              <span className="downloads-meta-item">{t("最新版本：")}{androidLatest?.version || '—'}</span>
              <span className="downloads-meta-item">{t("大小：")}{fmtBytes(androidLatest?.size)}</span>
            </div>

            {androidDownload ? (
              <a className="downloads-primary" href={androidDownload}>{t("下载 APK")}</a>
            ) : (
              <div className="downloads-muted">{t("暂无已发布 Android 包")}</div>
            )}

            <div className="downloads-footnote">{t("Android 分发通过")}<code>/api/android-update</code>{t("；若浏览器阻止下载，请改用系统下载器或复制链接。")}</div>
          </div>

          <div className="downloads-card downloads-card--cli">
            <div className="downloads-card-head">
              <div>
                <div className="downloads-card-kicker">CLI</div>
                <div className="downloads-card-title">Flops Headless</div>
              </div>
              <div className="downloads-card-tag">{t("命令行安装")}</div>
            </div>

            <div className="downloads-block">
              <div className="downloads-block-head">
                <div className="downloads-block-title">
                  {cliOs === 'windows' ? t("一键安装（Windows）") : t("一键安装（Linux / macOS）")}
                </div>
                <div style={{ display: 'flex', gap: '12px', flexWrap: 'wrap' }}>
                  <div
                    className="downloads-channel-toggle"
                    role="tablist"
                    aria-label={t("选择操作系统")}
                  >
                    <button
                      type="button"
                      role="tab"
                      aria-selected={cliOs === 'windows'}
                      className={`downloads-channel-btn ${cliOs === 'windows' ? 'is-active' : ''}`}
                      onClick={() => setCliOs('windows')}
                      title={t("Windows（PowerShell 安装）")}
                    >
                      Windows
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={cliOs === 'unix'}
                      className={`downloads-channel-btn ${cliOs === 'unix' ? 'is-active' : ''}`}
                      onClick={() => setCliOs('unix')}
                      title={t("Linux / macOS（bash 安装）")}
                    >
                      Linux / macOS
                    </button>
                  </div>
                  <div
                    className="downloads-channel-toggle"
                    role="tablist"
                    aria-label={t("选择安装通道")}
                  >
                    <button
                      type="button"
                      role="tab"
                      aria-selected={effectiveChannel === 'stable'}
                      className={`downloads-channel-btn ${effectiveChannel === 'stable' ? 'is-active' : ''}`}
                      onClick={() => setCliChannel('stable')}
                      title={t("最新已发布版本")}
                    >{t("稳定版")}</button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={effectiveChannel === 'beta'}
                      className={`downloads-channel-btn ${effectiveChannel === 'beta' ? 'is-active' : ''}`}
                      onClick={() => setCliChannel('beta')}
                      disabled={!cliCurrentBeta}
                      title={
                        cliCurrentBeta
                          ? t("已上传但未发布的最新版本（超前体验）")
                          : cliOs === 'windows'
                            ? t("当前没有 windows-x64 Beta 版本")
                            : t("当前没有 Beta 版本")
                      }
                    >
                      Beta
                    </button>
                  </div>
                </div>
              </div>
              {cliCurrentSnippet ? (
                <div className="downloads-snippet-wrap">
                  <pre className="downloads-snippet">{cliCurrentSnippet}</pre>
                  <button
                    type="button"
                    className="downloads-snippet-copy"
                    onClick={() => copyText(`cli-install-${cliOs}-${effectiveChannel}`, cliCurrentSnippet)}
                    aria-label={t("复制安装命令")}
                    title={copiedKey === `cli-install-${cliOs}-${effectiveChannel}` ? t("已复制") : t("复制命令")}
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
              ) : (
                <div className="downloads-muted">{t("暂无 CLI 安装信息")}</div>
              )}
            </div>

            {cliInfo?.note ? <div className="downloads-footnote">{cliInfo.note}</div> : null}
          </div>

          <div className="downloads-card downloads-card--frn-link">
            <div className="downloads-card-head">
              <div>
                <div className="downloads-card-kicker">Resource Node</div>
                <div className="downloads-card-title">FlopsResourceNode（FRN）</div>
              </div>
              <div className="downloads-card-tag">{t("专页")}</div>
            </div>
            <p className="downloads-muted downloads-frn-teaser-text">{t("在本机运行 Ollama 等资源、通过隧道提供给云端使用的说明与安装包，请前往独立页面查看与下载。")}</p>
            <button type="button" className="downloads-primary" onClick={() => navigate('/download_frn')}>{t("进入 FRN 专页")}</button>
          </div>
        </div>
      ) : null}
    </div>
  );
}


import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import './AdminTtsVoiceTest.css';

const API_ADMIN_TTS_VOICES = '/api/admin/tts/voices';
const API_ADMIN_TTS_PREVIEW = '/api/admin/tts/preview';
const DEFAULT_PREVIEW_TEXT = '你好，我是豆包语音，现在正在试听这个音色。';
const DEFAULT_MAX_CHARS = 200;

const SAMPLE_PRESETS = [
  { label: '中文日常', text: '你好，我是豆包语音，现在正在试听这个音色。' },
  { label: '中英双语', text: '欢迎使用 Flops，我们可以在这里测试 Doubao TTS 的中英文朗读效果。' },
  { label: '播报长句', text: '今天傍晚有阵雨，出门记得带伞；后台任务完成后我会第一时间为你播报最新进展。' },
];

function genderLabel(gender) {
  if (gender === 'female') return '女声';
  if (gender === 'male') return '男声';
  return '其他';
}

export default function AdminTtsVoiceTest({ getAuthHeaders }) {
  const [catalog, setCatalog] = useState(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [previewText, setPreviewText] = useState(DEFAULT_PREVIEW_TEXT);
  const [genderFilter, setGenderFilter] = useState('all');

  const [activeSpeaker, setActiveSpeaker] = useState('');
  const [synthesizingSpeaker, setSynthesizingSpeaker] = useState('');
  const [playingSpeaker, setPlayingSpeaker] = useState('');
  const [audioUrl, setAudioUrl] = useState('');
  const [lastResult, setLastResult] = useState(null);
  const [previewError, setPreviewError] = useState(null);

  const audioRef = useRef(null);
  const abortRef = useRef(null);
  const audioUrlRef = useRef('');

  const revokeAudioUrl = useCallback(() => {
    if (audioUrlRef.current) {
      try {
        URL.revokeObjectURL(audioUrlRef.current);
      } catch {
        /* ignore */
      }
      audioUrlRef.current = '';
    }
  }, []);

  const stopPlayback = useCallback(() => {
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
    const el = audioRef.current;
    if (el) {
      try {
        el.pause();
        el.currentTime = 0;
      } catch {
        /* ignore */
      }
    }
    setSynthesizingSpeaker('');
    setPlayingSpeaker('');
  }, []);

  useEffect(() => {
    return () => {
      if (abortRef.current) abortRef.current.abort();
      revokeAudioUrl();
    };
  }, [revokeAudioUrl]);

  const loadCatalog = useCallback(async () => {
    setLoading(true);
    setLoadError('');
    try {
      const res = await fetch(API_ADMIN_TTS_VOICES, { headers: getAuthHeaders() });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : `加载失败 (HTTP ${res.status})`);
      }
      setCatalog(data);
      if (typeof data.default_preview_text === 'string' && data.default_preview_text.trim()) {
        setPreviewText((prev) => (prev === DEFAULT_PREVIEW_TEXT ? data.default_preview_text : prev));
      }
    } catch (err) {
      setLoadError(err?.message || '音色列表加载失败');
    } finally {
      setLoading(false);
    }
  }, [getAuthHeaders]);

  useEffect(() => {
    loadCatalog();
  }, [loadCatalog]);

  const voices = useMemo(
    () => (Array.isArray(catalog?.voices) ? catalog.voices : []),
    [catalog],
  );
  const maxChars = Number(catalog?.max_preview_chars) || DEFAULT_MAX_CHARS;

  const filteredVoices = useMemo(() => {
    if (genderFilter === 'all') return voices;
    return voices.filter((v) => v.gender === genderFilter);
  }, [voices, genderFilter]);

  const activeVoiceObj = useMemo(
    () => voices.find((v) => v.id === activeSpeaker) || null,
    [voices, activeSpeaker],
  );

  const handleAudition = useCallback(
    async (voice) => {
      if (!voice?.id) return;
      stopPlayback();
      setActiveSpeaker(voice.id);
      setSynthesizingSpeaker(voice.id);
      setPreviewError(null);

      const controller = new AbortController();
      abortRef.current = controller;

      try {
        const res = await fetch(API_ADMIN_TTS_PREVIEW, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...getAuthHeaders(),
          },
          body: JSON.stringify({
            speaker: voice.id,
            text: previewText.trim() || DEFAULT_PREVIEW_TEXT,
          }),
          signal: controller.signal,
        });

        if (!res.ok) {
          let errBody = {};
          try {
            errBody = await res.json();
          } catch {
            /* ignore */
          }
          setPreviewError({
            status: res.status,
            speaker: voice.id,
            name: voice.name,
            code: errBody?.error_code ?? null,
            detail: errBody?.detail || `合成失败 (HTTP ${res.status})`,
            logid: errBody?.logid || '',
          });
          setLastResult(null);
          return;
        }

        const blob = await res.blob();
        if (controller.signal.aborted) return;

        revokeAudioUrl();
        const nextUrl = URL.createObjectURL(blob);
        audioUrlRef.current = nextUrl;
        setAudioUrl(nextUrl);
        setLastResult({
          speaker: res.headers.get('X-TTS-Speaker') || voice.id,
          name: voice.name,
          resourceId: res.headers.get('X-TTS-Resource-Id') || catalog?.resource_id || '',
          sampleRate: Number(res.headers.get('X-TTS-Sample-Rate') || 24000),
          durationMs: Number(res.headers.get('X-TTS-Duration-Ms') || 0),
          elapsedMs: Number(res.headers.get('X-TTS-Elapsed-Ms') || 0),
          logid: res.headers.get('X-TTS-Logid') || '',
          bytes: blob.size,
        });

        // Wait one tick so <audio src={audioUrl}> picks up the new object URL before play()
        setTimeout(() => {
          const el = audioRef.current;
          if (!el) return;
          el.load();
          const p = el.play();
          if (p && typeof p.catch === 'function') {
            p.catch(() => {
              /* 浏览器拦截自动播放时保留 audio 控件供手动点播 */
            });
          }
        }, 0);
      } catch (err) {
        if (err?.name === 'AbortError') return;
        setPreviewError({
          status: 0,
          speaker: voice.id,
          name: voice.name,
          code: null,
          detail: err?.message || '网络请求失败',
          logid: '',
        });
      } finally {
        if (abortRef.current === controller) {
          abortRef.current = null;
        }
        setSynthesizingSpeaker((cur) => (cur === voice.id ? '' : cur));
      }
    },
    [stopPlayback, getAuthHeaders, previewText, revokeAudioUrl, catalog],
  );

  return (
    <div className="admin-tts-test">
      <section className="admin-tts-header-card">
        <div className="admin-tts-header-top">
          <div>
            <h2 className="admin-tts-title">豆包朗读音色试听测试</h2>
            <p className="admin-tts-subtitle">
              直接调用服务端真实火山引擎 TTS 合成每个可用音色并播放；试听过程不会读取或修改任何账号的朗读音色偏好。
            </p>
          </div>
          <button
            type="button"
            className="admin-rn-btn admin-rn-btn--secondary"
            onClick={loadCatalog}
            disabled={loading}
          >
            {loading ? '刷新中…' : '刷新目录'}
          </button>
        </div>

        {catalog ? (
          <div className="admin-tts-meta-pills">
            <span className="admin-tts-pill">引擎：{catalog.engine}</span>
            <span className="admin-tts-pill">Resource ID：<code>{catalog.resource_id}</code></span>
            <span
              className={`admin-tts-pill ${catalog.configured ? 'admin-tts-pill--ok' : 'admin-tts-pill--warn'}`}
            >
              凭据状态：{catalog.configured ? '已配置' : '未配置'}
            </span>
            <span className="admin-tts-pill">可用音色：{voices.length} 个</span>
          </div>
        ) : null}

        {loadError ? (
          <div className="admin-tts-status-error" role="alert">
            音色目录加载失败：{loadError}
          </div>
        ) : null}
      </section>

      <section className="admin-tts-composer-card">
        <div className="admin-tts-composer-top">
          <label className="admin-tts-composer-label" htmlFor="admin-tts-preview-text">
            试听文本
          </label>
          <div className="admin-tts-presets">
            {SAMPLE_PRESETS.map((preset) => (
              <button
                key={preset.label}
                type="button"
                className="admin-rn-btn admin-rn-btn--secondary"
                onClick={() => setPreviewText(preset.text)}
              >
                {preset.label}
              </button>
            ))}
          </div>
        </div>
        <textarea
          id="admin-tts-preview-text"
          className="admin-tts-textarea"
          value={previewText}
          maxLength={maxChars}
          onChange={(e) => setPreviewText(e.target.value)}
          placeholder={DEFAULT_PREVIEW_TEXT}
        />
        <div className="admin-tts-composer-footer">
          <span className="admin-tts-char-count">
            {previewText.length} / {maxChars} 字
          </span>
          {activeVoiceObj ? (
            <button
              type="button"
              className="admin-rn-btn admin-rn-btn--primary"
              disabled={Boolean(synthesizingSpeaker)}
              onClick={() => handleAudition(activeVoiceObj)}
            >
              {synthesizingSpeaker === activeVoiceObj.id
                ? '合成中…'
                : `重新试听：${activeVoiceObj.name}`}
            </button>
          ) : null}
        </div>
      </section>

      <section className="admin-tts-player-card">
        <div className="admin-tts-player-row">
          <div className="admin-tts-player-info">
            <strong>
              {synthesizingSpeaker
                ? `正在合成：${activeVoiceObj?.name || synthesizingSpeaker}`
                : lastResult
                  ? `当前试听：${lastResult.name}`
                  : '点击下方任意音色的「试听」开始真实合成'}
            </strong>
            {lastResult ? (
              <span className="admin-tts-char-count">
                <code className="admin-tts-speaker-code">{lastResult.speaker}</code>
                {' · '}音频 {(lastResult.durationMs / 1000).toFixed(2)}s
                {' · '}合成耗时 {lastResult.elapsedMs}ms
                {' · '}大小 {(lastResult.bytes / 1024).toFixed(1)} KB
                {lastResult.logid ? ` · logid: ${lastResult.logid}` : ''}
              </span>
            ) : null}
          </div>
          <audio
            ref={audioRef}
            className="admin-tts-player-audio"
            controls
            src={audioUrl || undefined}
            onPlay={() => setPlayingSpeaker(activeSpeaker)}
            onPause={() => setPlayingSpeaker('')}
            onEnded={() => setPlayingSpeaker('')}
          />
          <button
            type="button"
            className="admin-rn-btn admin-rn-btn--secondary"
            onClick={stopPlayback}
            disabled={!synthesizingSpeaker && !playingSpeaker}
          >
            停止
          </button>
        </div>

        {previewError ? (
          <div className="admin-tts-status-error" role="alert">
            <strong>
              试听失败（{previewError.name} / <code>{previewError.speaker}</code>）
            </strong>
            <div>
              {previewError.status ? `HTTP ${previewError.status}` : '请求异常'}
              {previewError.code != null ? ` · 错误码 ${previewError.code}` : ''}
              {' · '}
              {previewError.detail}
              {previewError.logid ? ` · logid: ${previewError.logid}` : ''}
            </div>
          </div>
        ) : null}
      </section>

      <section className="admin-tts-table-card">
        <div className="admin-tts-toolbar">
          <div className="admin-tts-filter-group">
            {[
              ['all', `全部 (${voices.length})`],
              ['female', `女声 (${voices.filter((v) => v.gender === 'female').length})`],
              ['male', `男声 (${voices.filter((v) => v.gender === 'male').length})`],
            ].map(([key, label]) => (
              <button
                key={key}
                type="button"
                className={`admin-rn-btn ${genderFilter === key ? 'admin-rn-btn--primary' : 'admin-rn-btn--secondary'}`}
                onClick={() => setGenderFilter(key)}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        <div className="admin-tts-table-wrap">
          <table className="admin-tts-table">
            <thead>
              <tr>
                <th>音色名称</th>
                <th>性别 / 语言</th>
                <th>风格与说明</th>
                <th>Speaker ID</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {filteredVoices.map((voice) => {
                const isSynthesizing = synthesizingSpeaker === voice.id;
                const isPlaying = playingSpeaker === voice.id;
                const isActive = activeSpeaker === voice.id;
                return (
                  <tr
                    key={voice.id}
                    className={isActive ? 'admin-tts-row--active' : undefined}
                  >
                    <td><strong>{voice.name}</strong></td>
                    <td>{genderLabel(voice.gender)} · {voice.language || 'zh'}</td>
                    <td>
                      {voice.style ? <div>{voice.style}</div> : null}
                      {voice.description ? (
                        <div className="admin-tts-char-count">{voice.description}</div>
                      ) : null}
                    </td>
                    <td>
                      <code className="admin-tts-speaker-code">{voice.id}</code>
                    </td>
                    <td>
                      {isPlaying ? (
                        <button
                          type="button"
                          className="admin-rn-btn admin-rn-btn--secondary"
                          onClick={stopPlayback}
                        >
                          停止
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="admin-rn-btn admin-rn-btn--primary"
                          disabled={Boolean(synthesizingSpeaker)}
                          onClick={() => handleAudition(voice)}
                        >
                          {isSynthesizing ? '合成中…' : '试听'}
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
              {!loading && filteredVoices.length === 0 ? (
                <tr>
                  <td colSpan={5} className="admin-tts-char-count">
                    暂无符合条件的音色
                  </td>
                </tr>
              ) : null}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

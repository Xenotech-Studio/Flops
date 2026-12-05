import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AdminTtsStreamPlayer } from '../utils/adminTtsStreamPlayer.js';
import './AdminTtsVoiceTest.css';

const API_ADMIN_TTS_VOICES = '/api/admin/tts/voices';
const DEFAULT_PREVIEW_TEXT =
  '已经可以试听了。打开 Admin 音色试听，或从管理面板进入统计与监控、音色试听，点击任意音色旁的试听。也可以自定义试听文本，试听不会改变账号的朗读音色。音色选择里的跟随服务端默认也已移除，默认音色现在和其他音色一样显示。Mac 桌面端如果还是旧界面，按一次 Command R 刷新即可。生产环境已实测生成两种音色的音频，但尚未验证浏览器实际点击和扬声器播放。';
const DEFAULT_MAX_CHARS = 500;

const SAMPLE_PRESETS = [
  { label: '默认文案', text: DEFAULT_PREVIEW_TEXT },
  { label: '中英双语', text: '欢迎使用 Flops，我们可以在这里流式试听 Doubao TTS 的中英文朗读效果。' },
  { label: '播报短句', text: '今天傍晚有阵雨，出门记得带伞；后台任务完成后我会第一时间为你播报最新进展。' },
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

  const [streamState, setStreamState] = useState({ state: 'idle', speaker: '', name: '' });
  const [streamMetrics, setStreamMetrics] = useState(null);
  const [previewError, setPreviewError] = useState(null);

  const getAuthHeadersRef = useRef(getAuthHeaders);
  getAuthHeadersRef.current = getAuthHeaders;
  const playerRef = useRef(null);

  const getPlayer = useCallback(() => {
    if (!playerRef.current) {
      playerRef.current = new AdminTtsStreamPlayer({
        getAuthHeaders: () => getAuthHeadersRef.current(),
        onStateChange: (next) => setStreamState(next),
        onMetrics: (next) => setStreamMetrics(next),
        onError: (err) => setPreviewError(err),
      });
    }
    return playerRef.current;
  }, []);

  useEffect(() => {
    return () => {
      if (playerRef.current) {
        playerRef.current.dispose();
        playerRef.current = null;
      }
    };
  }, []);

  const loadCatalog = useCallback(async () => {
    setLoading(true);
    setLoadError('');
    try {
      const res = await fetch(API_ADMIN_TTS_VOICES, { headers: getAuthHeadersRef.current() });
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
  }, []);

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

  const stopAudition = useCallback(() => {
    if (playerRef.current) {
      playerRef.current.stop();
    }
  }, []);

  const handleAudition = useCallback(
    (voice) => {
      if (!voice?.id) return;
      setPreviewError(null);
      const player = getPlayer();
      player.start({
        speaker: voice.id,
        name: voice.name,
        text: previewText.trim() || DEFAULT_PREVIEW_TEXT,
      });
    },
    [getPlayer, previewText],
  );

  const isBusy = streamState.state === 'connecting' || streamState.state === 'playing';

  return (
    <div className="admin-tts-test">
      <section className="admin-tts-header-card">
        <div className="admin-tts-header-top">
          <div>
            <h2 className="admin-tts-title">豆包朗读音色试听测试</h2>
            <p className="admin-tts-subtitle">
              点击任意音色旁的「试听」立即流式合成并边播边传（无需二次点击）；试听过程不会读取或修改任何账号的朗读音色偏好。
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
          {isBusy ? (
            <div className="admin-tts-live-status" role="status">
              <span>
                {streamState.state === 'connecting'
                  ? `正在连接并合成：${streamState.name}…`
                  : `正在流式播放：${streamState.name}`}
                {streamMetrics?.firstChunkMs != null ? ` · 首段 ${streamMetrics.firstChunkMs}ms` : ''}
                {streamMetrics?.chunkCount ? ` · 已收 ${streamMetrics.chunkCount} 段` : ''}
              </span>
              <button
                type="button"
                className="admin-rn-btn admin-rn-btn--secondary"
                onClick={stopAudition}
              >
                停止
              </button>
            </div>
          ) : null}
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
                const isActiveRow = streamState.speaker === voice.id && isBusy;
                const isConnecting = isActiveRow && streamState.state === 'connecting';
                return (
                  <tr
                    key={voice.id}
                    className={isActiveRow ? 'admin-tts-row--active' : undefined}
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
                      {isActiveRow ? (
                        <button
                          type="button"
                          className="admin-rn-btn admin-rn-btn--secondary"
                          onClick={stopAudition}
                        >
                          {isConnecting ? '连接中 · 停止' : '停止'}
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="admin-rn-btn admin-rn-btn--primary"
                          onClick={() => handleAudition(voice)}
                        >
                          试听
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

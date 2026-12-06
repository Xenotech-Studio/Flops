import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useAuthContext } from '../userSystem/app/index.js';
import {
  DEFAULT_TTS_SPEAKER,
  FALLBACK_TTS_VOICES,
  fetchTtsVoicesState,
  findVoiceById,
  normalizeTtsVoicesState,
  saveTtsSpeakerPreference,
  saveTtsSpeechRatePreference,
  TTS_SPEECH_RATE_MIN,
  TTS_SPEECH_RATE_MAX,
} from '../utils/ttsVoices.js';
import { TtsVoicePreviewPlayer } from '../utils/ttsPreviewPlayer.js';

const INITIAL_STATE = normalizeTtsVoicesState({
  default_speaker: DEFAULT_TTS_SPEAKER,
  selected_speaker: '',
  voices: FALLBACK_TTS_VOICES,
});

export default function TtsVoiceSettings() {
  const { token, getAuthHeaders } = useAuthContext();
  const [voiceState, setVoiceState] = useState(INITIAL_STATE);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [draftRate, setDraftRate] = useState(null);
  const speechRate = draftRate ?? voiceState.speechRate;
  const previewRateRef = useRef(null);
  const [statusMsg, setStatusMsg] = useState('');
  const [errorMsg, setErrorMsg] = useState('');
  const [previewState, setPreviewState] = useState({ state: 'idle', speaker: '' });
  const [previewError, setPreviewError] = useState('');
  const mountedRef = useRef(true);
  const authHeadersRef = useRef(getAuthHeaders);
  const playerRef = useRef(null);

  useEffect(() => {
    authHeadersRef.current = getAuthHeaders;
  }, [getAuthHeaders]);

  useEffect(() => {
    mountedRef.current = true;
    const player = new TtsVoicePreviewPlayer({
      getAuthHeaders: () => authHeadersRef.current?.() || {},
      onStateChange: (next) => {
        if (mountedRef.current) setPreviewState(next);
      },
      onError: (msg) => {
        if (mountedRef.current) setPreviewError(msg);
      },
    });
    playerRef.current = player;
    return () => {
      mountedRef.current = false;
      player.dispose();
      playerRef.current = null;
    };
  }, []);

  const loadVoices = useCallback(async () => {
    if (!token) {
      setVoiceState(INITIAL_STATE);
      setLoading(false);
      return;
    }
    setLoading(true);
    setErrorMsg('');
    try {
      const next = await fetchTtsVoicesState({ headers: getAuthHeaders() });
      if (mountedRef.current) setVoiceState(next);
    } catch (err) {
      if (mountedRef.current) {
        setErrorMsg(err?.message || '音色列表加载失败');
      }
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  }, [token, getAuthHeaders]);

  useEffect(() => {
    setDraftRate(null);
    loadVoices();
  }, [loadVoices]);

  const effectiveVoice = useMemo(
    () => findVoiceById(voiceState.voices, voiceState.effectiveSpeaker),
    [voiceState.voices, voiceState.effectiveSpeaker],
  );

  const handleSelectVoice = useCallback(
    async (nextSpeaker) => {
      if (saving || !token || nextSpeaker === voiceState.effectiveSpeaker) return;
      const previous = voiceState;
      setVoiceState({
        ...previous,
        selectedSpeaker: nextSpeaker,
        effectiveSpeaker: nextSpeaker || previous.defaultSpeaker,
      });
      setSaving(true);
      setStatusMsg('');
      setErrorMsg('');
      try {
        await saveTtsSpeakerPreference(nextSpeaker, { headers: getAuthHeaders() });
        if (mountedRef.current) setStatusMsg('已保存，下次朗读生效');
      } catch (err) {
        if (mountedRef.current) {
          setVoiceState(previous);
          setErrorMsg(`保存失败：${err?.message || '请重试'}`);
        }
      } finally {
        if (mountedRef.current) setSaving(false);
      }
    },
    [voiceState, saving, token, getAuthHeaders],
  );

  const handleSaveSpeechRate = async () => {
    if (!token || saving || speechRate == null) return;
    setSaving(true);
    setStatusMsg('');
    setErrorMsg('');
    try {
      await saveTtsSpeechRatePreference(speechRate, { headers: getAuthHeaders() });
      if (mountedRef.current) {
        setVoiceState((previous) => ({ ...previous, speechRate }));
        setDraftRate(null);
        setStatusMsg('语速已保存，下轮朗读生效');
      }
    } catch (err) {
      if (mountedRef.current) setErrorMsg(`语速保存失败：${err?.message || '请重试'}`);
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  };

  const handlePreviewToggle = useCallback(
    (speakerId) => {
      const player = playerRef.current;
      if (!player || !token) return;
      setPreviewError('');
      if (previewState.speaker === speakerId && previewState.state !== 'idle' && previewRateRef.current === speechRate) {
        player.stop();
        return;
      }
      // 必须在点击同步栈内启动，保证 AudioContext 解锁且绝不改变账号偏好
      previewRateRef.current = speechRate;
      player.start({ speaker: speakerId, speechRate });
    },
    [token, previewState.speaker, previewState.state, speechRate],
  );

  return (
    <section className="settings-card">
      <h2 className="settings-card-title">朗读音色</h2>
      <p className="settings-card-desc">
        选择朗读音色。偏好按账号跨端保存（Web / 桌面端 / 移动端同步），下一次语音合成自动生效；可直接点击「试听」即时流式播放，不改变当前账号音色。
      </p>
      <div className="settings-timezone-form">
        {voiceState.speechRate != null && (
          <div>
            <label htmlFor="tts-speech-rate">朗读语速 {speechRate}</label>
            <input
              id="tts-speech-rate"
              type="range"
              min={TTS_SPEECH_RATE_MIN}
              max={TTS_SPEECH_RATE_MAX}
              step={1}
              value={speechRate}
              disabled={loading || saving || !token}
              onChange={(event) => setDraftRate(event.currentTarget.valueAsNumber)}
            />
            <button type="button" onClick={handleSaveSpeechRate}
              disabled={loading || saving || !token || speechRate === voiceState.speechRate}>
              保存语速
            </button>
          </div>
        )}
        <div
          role="radiogroup"
          aria-label="朗读音色"
          style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}
        >
          {voiceState.voices.map((v) => {
            const isSelected = voiceState.effectiveSpeaker === v.id;
            const isPreviewing = previewState.speaker === v.id && previewState.state !== 'idle' && previewRateRef.current === speechRate;
            const isConnecting = isPreviewing && previewState.state === 'connecting';
            return (
              <div
                key={v.id}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: '12px',
                  padding: '8px 12px',
                  borderRadius: '8px',
                  border: '1px solid var(--border-color, rgba(127,127,127,0.22))',
                }}
              >
                <label
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '8px',
                    cursor: loading || saving || !token ? 'default' : 'pointer',
                    flex: 1,
                    margin: 0,
                  }}
                >
                  <input
                    type="radio"
                    name="settings-tts-voice"
                    value={v.id}
                    checked={isSelected}
                    disabled={loading || saving || !token}
                    onChange={() => handleSelectVoice(v.id)}
                  />
                  <span>{v.name}</span>
                </label>
                <button
                  type="button"
                  className="settings-btn-secondary"
                  disabled={!token || voiceState.configured === false}
                  onClick={() => handlePreviewToggle(v.id)}
                  style={{ padding: '4px 12px', minWidth: '72px' }}
                >
                  {isConnecting ? '连接中…' : isPreviewing ? '停止' : '试听'}
                </button>
              </div>
            );
          })}
        </div>
        <p className="settings-rate-line">
          当前生效：<strong>{effectiveVoice ? effectiveVoice.name : '音色 A'}</strong>
        </p>
        {voiceState.configured === false ? (
          <p className="settings-card-desc" style={{ margin: 0 }}>
            当前服务端尚未配置语音合成凭据，已保存的音色选择将在配置凭据后生效。
          </p>
        ) : null}
        {statusMsg ? (
          <p className="settings-card-desc" style={{ margin: 0 }} role="status">
            {statusMsg}
          </p>
        ) : null}
        {errorMsg ? (
          <p className="settings-error-text" style={{ margin: 0 }} role="alert">
            {errorMsg}
          </p>
        ) : null}
        {previewError ? (
          <p className="settings-error-text" style={{ margin: 0 }} role="alert">
            试听失败：{previewError}
          </p>
        ) : null}
      </div>
    </section>
  );
}

/**
 * 服务端驱动 TTS 的「纯订阅者」:连 WS /api/ws/audio 收 PCM → 保音色 WSOLA/Web Audio 无缝播放。
 *
 * 架构翻转后,切句与合成都在后端做(见 backend/subsystems/tts_system/audio_broker.py):
 * 后端在该对话的 chat_v2 run 产出 token 时自己切句、调火山合成,按优先级单赢家裁决投递。
 *
 * 本模块同时负责：
 * - 携带本机 device_id 与聚焦 activate 上报（同类型多端/多标签不重叠播放）
 * - 断线退避重连与浏览器的 online 恢复
 * - channel_status 压制状态透传（被压制时强制清播放/暂停态，绝不叠音）
 * - 真暂停/继续（有界 60s PCM 缓冲上限 + 溢出优雅回退）与实时保音色变速
 * - 本机麦克风互斥闸门：真实开麦瞬间停播并清暂停态，开麦期间屏蔽并丢弃新朗读，关麦不积压补播。
 */

import { messageAudioController } from '../flops-chat-ui/tts/messageAudioController.js';
import { PcmStreamPlayer } from '../flops-chat-ui/tts/pcmStreamPlayer.js';
import {
  clampTtsSpeechRate,
  computeRelativePlaybackRate,
} from '../flops-chat-ui/tts/ttsSpeechRate.js';

const _RECONNECT_DELAYS = [1000, 2000, 5000];
const _LIVE_MAX_PAUSED_SAMPLES = 24000 * 60; // ~60s @ 24kHz (~2.88MB s16le) hard memory cap

const _activeMicHolders = new Set();
const _liveSubscribers = new Set();

export function isVoiceMicActive() {
  return _activeMicHolders.size > 0;
}

/** 真实麦克风开启时登记占用：0 → 1 瞬间通知所有活跃订阅者停播并屏蔽新朗读。 */
export function acquireVoiceMicGuard(holderId) {
  const key = String(holderId || 'default');
  const wasActive = _activeMicHolders.size > 0;
  _activeMicHolders.add(key);
  if (!wasActive) {
    try { messageAudioController.stop(); } catch { /* ignore */ }
    for (const sub of _liveSubscribers) {
      try { sub._onMicStateChanged(true); } catch { /* ignore */ }
    }
  }
}

/** 真实麦克风关闭/拆除时释放占用。仅在归零后允许后续新 speak_start 恢复播放（绝不补播旧段）。 */
export function releaseVoiceMicGuard(holderId) {
  const key = String(holderId || 'default');
  if (!_activeMicHolders.delete(key)) return;
  if (_activeMicHolders.size === 0) {
    for (const sub of _liveSubscribers) {
      try { sub._onMicStateChanged(false); } catch { /* ignore */ }
    }
  }
}

export class VoiceAudioSubscriber {
  constructor({
    token,
    conversationId,
    serverBaseUrl,
    deviceId,
    speechRate = 0,
    onAudioSaved,
    onStateChange,
    onStatusChange,
    onPlaybackChange,
    onLiveSync,
  } = {}) {
    this.token = token || '';
    this.conversationId = conversationId || '';
    this.serverBaseUrl = serverBaseUrl || '';
    this.deviceId = deviceId || '';
    this.onAudioSaved = typeof onAudioSaved === 'function' ? onAudioSaved : null;
    this.onStateChange = typeof onStateChange === 'function' ? onStateChange : null;
    this.onStatusChange = typeof onStatusChange === 'function' ? onStatusChange : null;
    this.onPlaybackChange = typeof onPlaybackChange === 'function' ? onPlaybackChange : null;
    this.onLiveSync = typeof onLiveSync === 'function' ? onLiveSync : null;

    this.state = 'idle'; // idle | connecting | open | disconnected
    this._wantConnected = false;
    this._reconnectTimer = null;
    this._reconnectAttempt = 0;

    this._ws = null;
    this._audioCtx = null;
    this._sampleRate = 24000;
    this._targetSpeechRate = clampTtsSpeechRate(speechRate);
    this._baseSpeechRate = 0;
    this._player = null;
    this._paused = false;
    this._pausedOverflow = false;

    this._currentRunId = null;
    this._currentSegIdx = 0;
    this._syncUnits = [];
    this._syncRafId = 0;
    this._audible = false;
    this._playing = false;
    this._burstEnded = true;
    this._suppressed = false;
    this._suppressedBy = '';

    this._onWindowOnline = () => {
      if (this._wantConnected && this.state === 'disconnected') {
        this._clearReconnectTimer();
        this._reconnectAttempt = 0;
        this._beginConnect();
      }
    };
  }

  connect() {
    this._wantConnected = true;
    this._clearReconnectTimer();
    this._reconnectAttempt = 0;
    _liveSubscribers.add(this);
    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('online', this._onWindowOnline);
    }
    if (this.state === 'connecting' || this.state === 'open') return;
    this._beginConnect();
  }

  disconnect() {
    this._wantConnected = false;
    this._clearReconnectTimer();
    this._reconnectAttempt = 0;
    _liveSubscribers.delete(this);
    if (typeof window !== 'undefined' && typeof window.removeEventListener === 'function') {
      window.removeEventListener('online', this._onWindowOnline);
    }
    this._teardownSocket();
    this._closeAudioCtx();
    this._setState('idle');
  }

  notifyActive() {
    this._send({ type: 'activate' });
  }

  setSpeechRate(rate) {
    this._targetSpeechRate = clampTtsSpeechRate(rate ?? 0);
    if (this._player) {
      this._player.setRate(computeRelativePlaybackRate(this._targetSpeechRate, this._baseSpeechRate));
    }
  }

  /** 真暂停实时朗读：冻结本地音频输出，保活 WS 接收进有界缓冲（不中断 AI/LLM 运行）。 */
  pause() {
    if (!this._playing || !this._audible || !this._player) return false;
    if (this._paused) return true;
    this._paused = true;
    this._stopSyncLoop();
    this._player.pause();
    const pos = this._player.getPlaybackPosition();
    try {
      this.onPlaybackChange?.({
        playing: false,
        paused: true,
        conversationId: this.conversationId,
        runId: this._currentRunId,
      });
    } catch { /* ignore */ }
    try {
      this.onLiveSync?.({
        playing: true,
        paused: true,
        conversationId: this.conversationId,
        runId: this._currentRunId,
        segIdx: pos ? pos.segIdx : this._currentSegIdx,
        timeMs: pos ? pos.timeMs : 0,
        units: this._syncUnits,
        speechRate: this._baseSpeechRate,
      });
    } catch { /* ignore */ }
    return true;
  }

  /** 从暂停位置继续实时朗读；若期间缓冲溢出或已被压制/开麦，返回 false 交由调用方走缓存/按需续播。 */
  resume() {
    if (!this._paused) return false;
    if (this._suppressed || isVoiceMicActive() || this._pausedOverflow || !this._player) {
      const wasOverflow = this._pausedOverflow;
      this._haltPlayback();
      return wasOverflow ? { resumed: false, overflowed: true } : false;
    }
    this._paused = false;
    this._player.setRate(computeRelativePlaybackRate(this._targetSpeechRate, this._baseSpeechRate));
    this._player.resume();
    try {
      this.onPlaybackChange?.({
        playing: true,
        paused: false,
        conversationId: this.conversationId,
        runId: this._currentRunId,
      });
    } catch { /* ignore */ }
    this._startSyncLoop();
    return true;
  }

  /** 用户主动「停止」:静音当前已排程的音频,但保持订阅(后续 run 仍会播)。 */
  stopPlayback() {
    if (!this._wantConnected) return;
    this._haltPlayback();
  }

  /** 点击结束按钮：通知服务端 abort 本对话当前实时朗读，同时本地立即消音清缓冲。 */
  stop() {
    if (this.conversationId && !this._suppressed) {
      this._send({ type: 'stop_playback', conversation_id: this.conversationId });
    }
    this._haltPlayback();
  }

  /** 仅当本端当前确在播报或暂停实时朗读时停止（供按需历史/选区播放互斥调用，绝不误伤被压制/他端）。 */
  stopIfPlaying() {
    if (this._playing || this._paused || this._player?.hasAudio()) {
      this.stop();
    }
  }

  // -------------------- internal --------------------

  _notifyPlayback(playing) {
    const prev = this._playing;
    this._playing = Boolean(playing);
    if (prev !== this._playing) {
      try {
        this.onPlaybackChange?.({
          playing: this._playing,
          paused: false,
          conversationId: this._playing ? this.conversationId : '',
          runId: this._playing ? this._currentRunId : null,
        });
      } catch { /* ignore */ }
    }
    if (!this._playing && !this._paused) {
      this._stopSyncLoop();
      try {
        this.onLiveSync?.({ playing: false, paused: false, conversationId: '', runId: null, segIdx: 0, timeMs: 0, units: [] });
      } catch { /* ignore */ }
    }
  }

  _stopSyncLoop() {
    if (this._syncRafId && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(this._syncRafId);
    }
    this._syncRafId = 0;
  }

  _startSyncLoop() {
    if (this._syncRafId || typeof requestAnimationFrame !== 'function') return;
    const tick = () => {
      if (!this._playing || this._paused || !this._audible || !this._player) {
        this._syncRafId = 0;
        return;
      }
      const pos = this._player.getPlaybackPosition();
      if (pos) {
        try {
          this.onLiveSync?.({
            playing: true,
            paused: false,
            conversationId: this.conversationId,
            runId: this._currentRunId,
            segIdx: pos.segIdx,
            timeMs: pos.timeMs,
            units: this._syncUnits,
            speechRate: this._baseSpeechRate,
          });
        } catch { /* ignore */ }
      }
      this._syncRafId = requestAnimationFrame(tick);
    };
    this._syncRafId = requestAnimationFrame(tick);
  }

  _setState(next) {
    if (next === this.state) return;
    this.state = next;
    try { this.onStateChange?.(next); } catch { /* ignore */ }
  }

  _setSuppressed(suppressed, suppressedBy) {
    const by = suppressed ? (suppressedBy || '') : '';
    if (suppressed === this._suppressed && by === this._suppressedBy) return;
    this._suppressed = suppressed;
    this._suppressedBy = by;
    try {
      this.onStatusChange?.({ suppressed: this._suppressed, suppressedBy: this._suppressedBy });
    } catch { /* ignore */ }
  }

  _onMicStateChanged(active) {
    if (!active) {
      return;
    }
    const wasPlaying = this._playing || this._paused || Boolean(this._player?.hasAudio());
    this._haltPlayback();
    if (wasPlaying && !this._suppressed && this.conversationId) {
      this._send({ type: 'stop_playback', conversation_id: this.conversationId });
    }
  }

  _disposePlayer() {
    if (this._player) {
      try { this._player.dispose(); } catch { /* ignore */ }
      this._player = null;
    }
  }

  _haltPlayback() {
    this._audible = false;
    this._paused = false;
    this._pausedOverflow = false;
    this._burstEnded = true;
    this._stopSyncLoop();
    this._disposePlayer();
    this._syncUnits = [];
    this._notifyPlayback(false);
    this._currentRunId = null;
  }

  _send(obj) {
    const ws = this._ws;
    if (ws && ws.readyState === WebSocket.OPEN) {
      try { ws.send(JSON.stringify(obj)); return true; } catch { /* ignore */ }
    }
    return false;
  }

  _clearReconnectTimer() {
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
  }

  _beginConnect() {
    this._setState('connecting');
    if (!this._audioCtx) {
      try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        this._audioCtx = new AudioCtx();
      } catch (e) {
        console.warn('[voiceAudio] AudioContext init failed:', e?.message || e);
        this._scheduleReconnect();
        return;
      }
    }
    if (this._audioCtx.state === 'suspended') {
      try { this._audioCtx.resume(); } catch { /* 首帧再试 */ }
    }
    this._openWebSocket();
  }

  _scheduleReconnect() {
    if (!this._wantConnected) return;
    this._clearReconnectTimer();
    this._setState('disconnected');
    const delay = _RECONNECT_DELAYS[Math.min(this._reconnectAttempt, _RECONNECT_DELAYS.length - 1)];
    this._reconnectAttempt += 1;
    this._reconnectTimer = setTimeout(() => {
      this._reconnectTimer = null;
      if (this._wantConnected) this._beginConnect();
    }, delay);
  }

  _openWebSocket() {
    const devicePart = this.deviceId ? `&device_id=${encodeURIComponent(this.deviceId)}` : '';
    const query = `/api/ws/audio?conversation_id=${encodeURIComponent(this.conversationId)}&access_token=${encodeURIComponent(this.token)}${devicePart}`;
    let url;
    if (this.serverBaseUrl) {
      try {
        const u = new URL(this.serverBaseUrl);
        const wsProto = u.protocol === 'https:' ? 'wss:' : 'ws:';
        url = `${wsProto}//${u.host}${query}`;
      } catch {
        console.warn('[voiceAudio] bad serverBaseUrl:', this.serverBaseUrl);
        this._scheduleReconnect();
        return;
      }
    } else {
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      url = `${proto}//${window.location.host}${query}`;
    }
    let ws;
    try {
      ws = new WebSocket(url);
    } catch (e) {
      console.warn('[voiceAudio] WS open failed:', e?.message || e);
      this._scheduleReconnect();
      return;
    }
    ws.binaryType = 'arraybuffer';
    this._ws = ws;
    ws.onmessage = (ev) => this._onWsMessage(ev);
    ws.onerror = () => { /* 静默：收尾在 onclose */ };
    ws.onclose = (ev) => {
      this._ws = null;
      if (!this._wantConnected) return;
      this._teardownSocket();
      if (ev && ev.code === 4401) {
        this._wantConnected = false;
        this._setState('idle');
        return;
      }
      this._scheduleReconnect();
    };
  }

  _ensurePlayer() {
    if (this._player || !this._audioCtx) return this._player;
    this._player = new PcmStreamPlayer({
      audioCtx: this._audioCtx,
      sampleRate: this._sampleRate,
      rate: computeRelativePlaybackRate(this._targetSpeechRate, this._baseSpeechRate),
      maxBufferedSamples: _LIVE_MAX_PAUSED_SAMPLES,
      onDrained: () => {
        if (this._burstEnded && !this._paused) {
          this._notifyPlayback(false);
        }
      },
      onOverflow: () => {
        this._pausedOverflow = true;
      },
    });
    return this._player;
  }

  _onWsMessage(ev) {
    if (typeof ev.data !== 'string') {
      this._enqueuePcm(ev.data);
      return;
    }
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.type === 'ready') {
      this._reconnectAttempt = 0;
      this._setState('open');
      if (Number(msg.sample_rate) > 0) this._sampleRate = Number(msg.sample_rate);
      return;
    }
    if (msg.type === 'channel_status') {
      const suppressed = msg.active === false;
      this._setSuppressed(suppressed, msg.suppressed_by);
      if (suppressed && (this._playing || this._paused || this._player?.hasAudio())) {
        this._haltPlayback();
      }
      return;
    }
    if (msg.type === 'speak_start') {
      if (Number(msg.sample_rate) > 0) this._sampleRate = Number(msg.sample_rate);
      if (msg.speech_rate != null) this._baseSpeechRate = clampTtsSpeechRate(msg.speech_rate);
      if (isVoiceMicActive()) {
        this._audible = false;
        this._burstEnded = false;
        this._notifyPlayback(false);
        this._currentRunId = msg.run_id || null;
        return;
      }
      if (this._currentRunId && msg.run_id && msg.run_id !== this._currentRunId) {
        this._paused = false;
        this._pausedOverflow = false;
        this._disposePlayer();
        this._syncUnits = [];
      } else if (!this._paused) {
        this._disposePlayer();
      }
      this._currentRunId = msg.run_id || null;
      this._currentSegIdx = Number.isFinite(Number(msg.seg)) ? Number(msg.seg) : 0;
      this._syncUnits = this._syncUnits.filter((u) => Number(u.seg ?? 0) !== this._currentSegIdx);
      this._audible = true;
      this._burstEnded = false;
      if (!this._paused) {
        this._notifyPlayback(true);
      }
      return;
    }
    if (msg.type === 'speak_sync') {
      const units = Array.isArray(msg.units) ? msg.units : [];
      if (units.length > 0 && this._audible) {
        this._syncUnits = [...this._syncUnits, ...units];
        if (!this._paused) this._startSyncLoop();
      }
      return;
    }
    if (msg.type === 'speak_end') {
      this._burstEnded = true;
      if (this._player) {
        this._player.markStreamEnded();
      } else if (!this._paused) {
        this._notifyPlayback(false);
      }
      return;
    }
    if (msg.type === 'audio_saved') {
      if (this.onAudioSaved && msg.run_id) this.onAudioSaved(msg.run_id, msg.audio || null);
      return;
    }
  }

  _enqueuePcm(arrayBuffer) {
    if (!this._wantConnected || !this._audioCtx) return;
    if (!this._audible || isVoiceMicActive()) {
      return;
    }
    const player = this._ensurePlayer();
    if (!player) return;
    player.setSampleRate(this._sampleRate);
    player.enqueuePcm(new Uint8Array(arrayBuffer), this._currentSegIdx);
    if (this._syncUnits.length > 0 && !this._paused) this._startSyncLoop();
  }

  _teardownSocket() {
    this._haltPlayback();
    this._setSuppressed(false, '');
    const ws = this._ws;
    this._ws = null;
    if (ws) {
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      try {
        if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) ws.close();
      } catch { /* ignore */ }
    }
  }

  _closeAudioCtx() {
    const ctx = this._audioCtx;
    this._audioCtx = null;
    if (ctx && ctx.state !== 'closed') ctx.close().catch(() => {});
  }
}

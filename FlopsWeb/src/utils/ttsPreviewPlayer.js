/**
 * 用户音色选择页真流式试听播放器（Web）：
 * 点击即同步解锁 AudioContext → 建连 WS /api/ws/tts?preview=1&speaker=... →
 * 收到 ready 后发 {"type":"preview"} → 每收到一帧 s16le PCM 立即排程到 Web Audio 播放。
 *
 * 试听绝不修改账号偏好；切换音色或点停止时递增代际、立即停止所有在播节点并向服务端发 cancel。
 */

import { normalizeSelectedSpeaker } from './ttsVoices.js';

export const WS_TTS_PATH = '/api/ws/tts';

export function extractBearerToken(headers) {
  if (!headers || typeof headers !== 'object') return '';
  const raw = headers.Authorization || headers.authorization || '';
  if (typeof raw !== 'string') return '';
  const m = raw.match(/^\s*Bearer\s+(.+?)\s*$/i);
  return m ? m[1] : '';
}

export function buildTtsPreviewWsUrl({ speaker, speechRate, token = '', locationObj = null } = {}) {
  const validSpeaker = normalizeSelectedSpeaker(speaker);
  if (!validSpeaker) {
    throw new Error('仅支持试听音色 A 或音色 B');
  }
  const loc = locationObj || (typeof window !== 'undefined' ? window.location : null);
  const proto = loc && loc.protocol === 'https:' ? 'wss:' : 'ws:';
  const host = (loc && loc.host) || 'localhost';
  const params = new URLSearchParams({ preview: '1', speaker: validSpeaker });
  if (speechRate != null) params.set('speech_rate', String(speechRate));
  if (token) {
    params.set('access_token', token);
  }
  return `${proto}//${host}${WS_TTS_PATH}?${params.toString()}`;
}

export class TtsVoicePreviewPlayer {
  constructor({
    getAuthHeaders,
    WebSocketImpl,
    AudioContextImpl,
    locationObj,
    onStateChange,
    onError,
  } = {}) {
    this._getAuthHeaders = typeof getAuthHeaders === 'function' ? getAuthHeaders : () => ({});
    this._WebSocketImpl = WebSocketImpl || null;
    this._AudioContextImpl = AudioContextImpl || null;
    this._locationObj = locationObj || null;
    this._onStateChange = typeof onStateChange === 'function' ? onStateChange : null;
    this._onError = typeof onError === 'function' ? onError : null;

    this._gen = 0;
    this._ws = null;
    this._audioCtx = null;
    this._activeSources = new Set();
    this._sampleRate = 24000;
    this._byteCarry = new Uint8Array(0);
    this._playhead = 0;
    this._doneReceived = false;
    this._receivedAudio = false;
    this._hasError = false;
    this._activeSpeaker = '';
    this._state = 'idle'; // idle | connecting | playing
  }

  _emitState(state, speaker = '') {
    this._state = state;
    try {
      this._onStateChange?.({ state, speaker });
    } catch {
      /* ignore */
    }
  }

  _emitError(message) {
    this._hasError = true;
    try {
      this._onError?.(String(message || '试听失败，请重试'));
    } catch {
      /* ignore */
    }
  }

  _ensureAudioContextUnlocked() {
    const AudioCtx =
      this._AudioContextImpl ||
      (typeof window !== 'undefined' && (window.AudioContext || window.webkitAudioContext));
    if (!AudioCtx) {
      throw new Error('当前浏览器不支持 Web Audio，无法流式播放音频');
    }
    if (!this._audioCtx || this._audioCtx.state === 'closed') {
      this._audioCtx = new AudioCtx();
    }
    if (this._audioCtx.state === 'suspended' && typeof this._audioCtx.resume === 'function') {
      const p = this._audioCtx.resume();
      if (p && typeof p.catch === 'function') {
        p.catch(() => {
          /* 首帧排程时再兜底 */
        });
      }
    }
  }

  _stopActiveSources() {
    for (const src of this._activeSources) {
      try {
        src.onended = null;
        src.stop();
      } catch {
        /* ignore */
      }
      try {
        src.disconnect();
      } catch {
        /* ignore */
      }
    }
    this._activeSources.clear();
    this._byteCarry = new Uint8Array(0);
    this._playhead = 0;
  }

  _closeSocket(sendCancel = true) {
    const ws = this._ws;
    this._ws = null;
    if (!ws) return;
    ws.onopen = null;
    ws.onmessage = null;
    ws.onerror = null;
    ws.onclose = null;
    try {
      if (sendCancel && ws.readyState === 1) {
        ws.send(JSON.stringify({ type: 'cancel' }));
      }
    } catch {
      /* ignore */
    }
    try {
      ws.close();
    } catch {
      /* ignore */
    }
  }

  stop() {
    this._gen += 1;
    this._doneReceived = false;
    this._receivedAudio = false;
    this._hasError = false;
    this._activeSpeaker = '';
    this._closeSocket(true);
    this._stopActiveSources();
    this._emitState('idle', '');
  }

  dispose() {
    this.stop();
    if (this._audioCtx) {
      try {
        this._audioCtx.close();
      } catch {
        /* ignore */
      }
      this._audioCtx = null;
    }
  }

  /** 必须在点击事件同步调用栈内触发，确保浏览器自动播放解锁生效。 */
  start({ speaker, speechRate }) {
    this.stop();
    const gen = this._gen;
    const validSpeaker = normalizeSelectedSpeaker(speaker);
    if (!validSpeaker) {
      this._emitError('仅支持试听音色 A 或音色 B');
      return;
    }

    this._activeSpeaker = validSpeaker;
    this._doneReceived = false;
    this._receivedAudio = false;
    this._hasError = false;
    this._sampleRate = 24000;

    try {
      this._ensureAudioContextUnlocked();
    } catch (err) {
      this._emitError(err?.message || '音频初始化失败');
      this._emitState('idle', '');
      return;
    }

    const WS = this._WebSocketImpl || (typeof WebSocket !== 'undefined' ? WebSocket : null);
    if (!WS) {
      this._emitError('当前环境不支持 WebSocket，无法流式试听');
      this._emitState('idle', '');
      return;
    }

    let url;
    try {
      const token = extractBearerToken(this._getAuthHeaders());
      url = buildTtsPreviewWsUrl({ speaker: validSpeaker, speechRate, token, locationObj: this._locationObj });
    } catch (err) {
      this._emitError(err?.message || '试听地址构造失败');
      this._emitState('idle', '');
      return;
    }

    this._emitState('connecting', validSpeaker);

    let ws;
    try {
      ws = new WS(url);
    } catch (err) {
      this._emitError(err?.message || '试听连接创建失败');
      this._emitState('idle', '');
      return;
    }

    ws.binaryType = 'arraybuffer';
    this._ws = ws;

    ws.onmessage = (ev) => {
      if (gen !== this._gen) return;
      if (typeof ev.data !== 'string') {
        this._handleBinaryPcm(gen, ev.data);
        return;
      }
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (msg.type === 'ready') {
        if (Number(msg.sample_rate) > 0) {
          this._sampleRate = Number(msg.sample_rate);
        }
        try {
          ws.send(JSON.stringify({ type: 'preview' }));
        } catch (err) {
          this._fail(gen, err?.message || '发送试听请求失败');
        }
        return;
      }
      if (msg.type === 'done') {
        this._doneReceived = true;
        this._closeSocket(false);
        if (!this._receivedAudio) {
          this._fail(gen, '未收到有效试听音频');
          return;
        }
        if (this._activeSources.size === 0) {
          this._activeSpeaker = '';
          this._emitState('idle', '');
        }
        return;
      }
      if (msg.type === 'error') {
        this._fail(gen, msg.message || '语音试听合成失败');
      }
    };

    ws.onerror = () => {
      if (gen !== this._gen || this._doneReceived || this._hasError) return;
      this._fail(gen, '试听连接失败，请检查登录状态或网络后重试');
    };

    ws.onclose = (ev) => {
      if (gen !== this._gen) return;
      this._ws = null;
      if (this._doneReceived || this._hasError) return;
      const code = Number(ev?.code || 0);
      let detail = ev?.reason || '试听连接异常断开';
      if (code === 4401) detail = '未登录或登录态已失效，请重新登录后试听';
      else if (code === 4400) detail = '仅支持试听音色 A 或音色 B';
      else if (code === 1011) detail = '当前服务端尚未配置语音合成凭据';
      this._fail(gen, detail);
    };
  }

  _fail(gen, message) {
    if (gen !== this._gen) return;
    this._closeSocket(false);
    this._stopActiveSources();
    this._activeSpeaker = '';
    this._emitError(message);
    this._emitState('idle', '');
  }

  _handleBinaryPcm(gen, raw) {
    if (gen !== this._gen) return;
    if (raw instanceof ArrayBuffer) {
      this._schedulePcmBytes(gen, new Uint8Array(raw));
      return;
    }
    if (ArrayBuffer.isView(raw)) {
      this._schedulePcmBytes(gen, new Uint8Array(raw.buffer, raw.byteOffset, raw.byteLength));
      return;
    }
    if (raw && typeof raw.arrayBuffer === 'function') {
      raw
        .arrayBuffer()
        .then((buf) => {
          if (gen === this._gen) this._schedulePcmBytes(gen, new Uint8Array(buf));
        })
        .catch(() => {
          /* ignore */
        });
    }
  }

  _schedulePcmBytes(gen, incoming) {
    if (gen !== this._gen || !this._audioCtx || !incoming || incoming.byteLength === 0) return;

    let bytes = incoming;
    if (this._byteCarry.byteLength > 0) {
      const merged = new Uint8Array(this._byteCarry.byteLength + incoming.byteLength);
      merged.set(this._byteCarry, 0);
      merged.set(incoming, this._byteCarry.byteLength);
      bytes = merged;
      this._byteCarry = new Uint8Array(0);
    }

    const usableLen = bytes.byteLength & ~1;
    if (usableLen < bytes.byteLength) {
      this._byteCarry = bytes.slice(usableLen);
    }
    if (usableLen === 0) return;

    const sampleCount = usableLen / 2;
    const view = new DataView(bytes.buffer, bytes.byteOffset, usableLen);
    const floats = new Float32Array(sampleCount);
    for (let i = 0; i < sampleCount; i += 1) {
      floats[i] = view.getInt16(i * 2, true) / 32768;
    }

    const ctx = this._audioCtx;
    if (ctx.state === 'suspended' && typeof ctx.resume === 'function') {
      try {
        const p = ctx.resume();
        if (p && typeof p.catch === 'function') p.catch(() => {});
      } catch {
        /* ignore */
      }
    }

    const audioBuffer = ctx.createBuffer(1, sampleCount, this._sampleRate);
    if (typeof audioBuffer.copyToChannel === 'function') {
      audioBuffer.copyToChannel(floats, 0);
    } else if (typeof audioBuffer.getChannelData === 'function') {
      audioBuffer.getChannelData(0).set(floats);
    }

    const source = ctx.createBufferSource();
    source.buffer = audioBuffer;
    source.connect(ctx.destination);

    const now = Number(ctx.currentTime || 0);
    const startAt = Math.max(now + 0.01, this._playhead);
    this._playhead = startAt + sampleCount / this._sampleRate;
    this._activeSources.add(source);

    source.onended = () => {
      this._activeSources.delete(source);
      if (gen !== this._gen) return;
      if (this._doneReceived && this._activeSources.size === 0) {
        this._activeSpeaker = '';
        this._emitState('idle', '');
      }
    };

    try {
      source.start(startAt);
    } catch (err) {
      this._activeSources.delete(source);
      this._fail(gen, err?.message || '浏览器音频播放失败');
      return;
    }

    this._receivedAudio = true;
    if (this._state !== 'playing') {
      this._emitState('playing', this._activeSpeaker);
    }
  }
}

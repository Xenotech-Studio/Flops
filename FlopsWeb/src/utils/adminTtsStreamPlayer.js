/**
 * Admin 音色真流式试听播放器：
 * 点击即同步解锁 AudioContext → 建连 WS /api/ws/admin/tts/preview → 每收到一帧 s16le PCM
 * 立即排程到 Web Audio 时间线播放（无需等完整 WAV，无需二次点击播放）。
 *
 * 切换音色或点停止时递增代际、立即停止所有在播 AudioBufferSourceNode 并通知服务端 cancel。
 */

export const WS_ADMIN_TTS_PREVIEW_PATH = '/api/ws/admin/tts/preview';

export function extractBearerToken(headers) {
  if (!headers || typeof headers !== 'object') return '';
  const raw = headers.Authorization || headers.authorization || '';
  if (typeof raw !== 'string') return '';
  const m = raw.match(/^\s*Bearer\s+(.+?)\s*$/i);
  return m ? m[1] : '';
}

export function buildAdminTtsPreviewWsUrl({ token = '', locationObj = null } = {}) {
  const loc = locationObj || (typeof window !== 'undefined' ? window.location : null);
  const proto = loc && loc.protocol === 'https:' ? 'wss:' : 'ws:';
  const host = (loc && loc.host) || 'localhost';
  const query = token ? `?access_token=${encodeURIComponent(token)}` : '';
  return `${proto}//${host}${WS_ADMIN_TTS_PREVIEW_PATH}${query}`;
}

export class AdminTtsStreamPlayer {
  constructor({
    getAuthHeaders,
    WebSocketImpl,
    AudioContextImpl,
    locationObj,
    onStateChange,
    onMetrics,
    onError,
  } = {}) {
    this._getAuthHeaders = typeof getAuthHeaders === 'function' ? getAuthHeaders : () => ({});
    this._WebSocketImpl = WebSocketImpl || null;
    this._AudioContextImpl = AudioContextImpl || null;
    this._locationObj = locationObj || null;
    this._onStateChange = typeof onStateChange === 'function' ? onStateChange : null;
    this._onMetrics = typeof onMetrics === 'function' ? onMetrics : null;
    this._onError = typeof onError === 'function' ? onError : null;

    this._gen = 0;
    this._ws = null;
    this._audioCtx = null;
    this._activeSources = new Set();
    this._sampleRate = 24000;
    this._byteCarry = new Uint8Array(0);
    this._playhead = 0;
    this._doneReceived = false;
    this._hasError = false;
    this._activeSpeaker = '';
    this._activeName = '';
    this._state = 'idle'; // idle | connecting | playing
    this._metrics = null;
  }

  _emitState(state, speaker = '', name = '') {
    this._state = state;
    try {
      this._onStateChange?.({ state, speaker, name });
    } catch {
      /* ignore */
    }
  }

  _emitMetrics(metrics) {
    this._metrics = metrics;
    try {
      this._onMetrics?.(metrics);
    } catch {
      /* ignore */
    }
  }

  _emitError(err) {
    this._hasError = true;
    try {
      this._onError?.(err);
    } catch {
      /* ignore */
    }
  }

  _ensureAudioContextUnlocked() {
    const AudioCtx =
      this._AudioContextImpl ||
      (typeof window !== 'undefined' && (window.AudioContext || window.webkitAudioContext));
    if (!AudioCtx) {
      throw new Error('当前浏览器不支持 Web Audio API，无法流式播放音频');
    }
    if (!this._audioCtx || this._audioCtx.state === 'closed') {
      this._audioCtx = new AudioCtx();
    }
    if (this._audioCtx.state === 'suspended' && typeof this._audioCtx.resume === 'function') {
      const resumePromise = this._audioCtx.resume();
      if (resumePromise && typeof resumePromise.catch === 'function') {
        resumePromise.catch(() => {
          /* 首包到来时会再检测 state 并给出明确提示 */
        });
      }
    }
    return this._audioCtx;
  }

  _stopSources() {
    for (const src of this._activeSources) {
      try {
        src.onended = null;
        src.stop();
        src.disconnect();
      } catch {
        /* ignore */
      }
    }
    this._activeSources.clear();
    this._byteCarry = new Uint8Array(0);
    this._playhead = 0;
  }

  _closeSocket(sendCancel = false) {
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
      if (ws.readyState === 0 || ws.readyState === 1) {
        ws.close();
      }
    } catch {
      /* ignore */
    }
  }

  /** 立即中止正在进行或播放中的试听。 */
  stop() {
    this._gen += 1;
    this._doneReceived = false;
    this._hasError = false;
    this._activeSpeaker = '';
    this._activeName = '';
    this._closeSocket(true);
    this._stopSources();
    this._emitState('idle', '', '');
  }

  /** 组件卸载清理，关闭 WebSocket 与 AudioContext。 */
  dispose() {
    this.stop();
    const ctx = this._audioCtx;
    this._audioCtx = null;
    if (ctx && ctx.state !== 'closed' && typeof ctx.close === 'function') {
      try {
        ctx.close().catch?.(() => {});
      } catch {
        /* ignore */
      }
    }
  }

  /** 必须在点击事件同步调用栈内触发，确保 AudioContext 自动播放解锁生效。 */
  start({ speaker, name = '', text = '' }) {
    this.stop();
    const gen = this._gen;
    const cleanSpeaker = String(speaker || '').trim();
    const displayName = String(name || cleanSpeaker);
    this._activeSpeaker = cleanSpeaker;
    this._activeName = displayName;
    this._doneReceived = false;
    this._hasError = false;
    this._sampleRate = 24000;

    try {
      this._ensureAudioContextUnlocked();
    } catch (err) {
      this._emitError({
        status: 0,
        speaker: cleanSpeaker,
        name: displayName,
        code: null,
        detail: err?.message || '音频上下文初始化失败',
        logid: '',
      });
      this._emitState('idle', '', '');
      return;
    }

    const WS = this._WebSocketImpl || (typeof WebSocket !== 'undefined' ? WebSocket : null);
    if (!WS) {
      this._emitError({
        status: 0,
        speaker: cleanSpeaker,
        name: displayName,
        code: null,
        detail: '当前环境不支持 WebSocket',
        logid: '',
      });
      this._emitState('idle', '', '');
      return;
    }

    const token = extractBearerToken(this._getAuthHeaders());
    const url = buildAdminTtsPreviewWsUrl({ token, locationObj: this._locationObj });
    const startedAt = Date.now();
    const metrics = {
      speaker: cleanSpeaker,
      name: displayName,
      resourceId: '',
      sampleRate: 24000,
      logid: '',
      chunkCount: 0,
      totalPcmBytes: 0,
      startedAt,
      firstChunkAt: null,
      firstChunkMs: null,
      doneReceivedAt: null,
      elapsedMs: null,
      durationMs: null,
    };
    this._emitMetrics(metrics);
    this._emitState('connecting', cleanSpeaker, displayName);

    let ws;
    try {
      ws = new WS(url);
    } catch (err) {
      this._emitError({
        status: 0,
        speaker: cleanSpeaker,
        name: displayName,
        code: null,
        detail: err?.message || '试听连接创建失败',
        logid: '',
      });
      this._emitState('idle', '', '');
      return;
    }

    ws.binaryType = 'arraybuffer';
    this._ws = ws;

    ws.onopen = () => {
      if (gen !== this._gen) return;
      try {
        ws.send(JSON.stringify({ type: 'preview', speaker: cleanSpeaker, text: String(text || '') }));
      } catch (err) {
        this._fail(gen, {
          status: 0,
          code: null,
          detail: err?.message || '发送试听请求失败',
          logid: '',
        });
      }
    };

    ws.onmessage = (ev) => {
      if (gen !== this._gen) return;
      if (typeof ev.data !== 'string') {
        this._handleBinaryPcm(gen, ev.data, metrics);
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
          metrics.sampleRate = this._sampleRate;
        }
        metrics.resourceId = String(msg.resource_id || '');
        metrics.logid = String(msg.logid || '');
        this._emitMetrics({ ...metrics });
        return;
      }
      if (msg.type === 'done') {
        this._doneReceived = true;
        metrics.doneReceivedAt = Date.now();
        metrics.elapsedMs = Number(msg.elapsed_ms ?? (metrics.doneReceivedAt - startedAt));
        metrics.durationMs = Number(msg.duration_ms ?? 0);
        if (msg.first_chunk_ms != null && metrics.firstChunkMs == null) {
          metrics.firstChunkMs = Number(msg.first_chunk_ms);
        }
        if (msg.logid) metrics.logid = String(msg.logid);
        this._emitMetrics({ ...metrics });
        this._closeSocket(false);
        if (this._activeSources.size === 0) {
          this._activeSpeaker = '';
          this._activeName = '';
          this._emitState('idle', '', '');
        }
        return;
      }
      if (msg.type === 'error') {
        this._fail(gen, {
          status: Number(msg.status_code || 502),
          code: msg.error_code ?? null,
          detail: String(msg.detail || '语音合成失败'),
          logid: String(msg.logid || metrics.logid || ''),
        });
      }
    };

    ws.onerror = () => {
      /* 详细关闭码在 onclose 中处理 */
    };

    ws.onclose = (ev) => {
      if (gen !== this._gen) return;
      this._ws = null;
      if (this._doneReceived || this._hasError) return;
      const code = ev?.code;
      let status = 0;
      let detail = ev?.reason || '试听连接意外断开';
      if (code === 4401) {
        status = 401;
        detail = '登录态已失效，请重新登录后再试';
      } else if (code === 4403) {
        status = 403;
        detail = '仅管理员账号可使用音色试听';
      }
      this._fail(gen, { status, code: code || null, detail, logid: metrics.logid || '' });
    };
  }

  _fail(gen, errInfo) {
    if (gen !== this._gen) return;
    const speaker = this._activeSpeaker;
    const name = this._activeName;
    this._closeSocket(false);
    this._stopSources();
    this._activeSpeaker = '';
    this._activeName = '';
    this._emitError({ speaker, name, ...errInfo });
    this._emitState('idle', '', '');
  }

  _handleBinaryPcm(gen, data, metrics) {
    if (gen !== this._gen || !this._audioCtx) return;
    const ctx = this._audioCtx;
    if (ctx.state === 'suspended' && typeof ctx.resume === 'function') {
      try {
        const p = ctx.resume();
        if (p && typeof p.catch === 'function') {
          p.catch((e) => {
            this._fail(gen, {
              status: 0,
              code: null,
              detail: `浏览器阻止了音频播放（${e?.name || e?.message || 'NotAllowedError'}），请检查页面音频权限`,
              logid: metrics.logid || '',
            });
          });
        }
      } catch {
        /* ignore */
      }
    }

    const incoming = data instanceof Uint8Array ? data : new Uint8Array(data);
    const merged = new Uint8Array(this._byteCarry.length + incoming.length);
    merged.set(this._byteCarry, 0);
    merged.set(incoming, this._byteCarry.length);
    const usable = merged.length - (merged.length % 2);
    this._byteCarry = merged.slice(usable);
    if (usable <= 0) return;

    const int16 = new Int16Array(merged.buffer, 0, usable / 2);
    const float32 = new Float32Array(int16.length);
    for (let i = 0; i < int16.length; i++) {
      float32[i] = int16[i] / 0x8000;
    }

    const buffer = ctx.createBuffer(1, float32.length, this._sampleRate);
    buffer.getChannelData(0).set(float32);
    const src = ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(ctx.destination);

    const now = ctx.currentTime;
    const startAt = Math.max(now + 0.02, this._playhead);
    this._playhead = startAt + buffer.duration;
    this._activeSources.add(src);

    src.onended = () => {
      this._activeSources.delete(src);
      if (gen !== this._gen) return;
      if (this._doneReceived && this._activeSources.size === 0) {
        this._activeSpeaker = '';
        this._activeName = '';
        this._emitState('idle', '', '');
      }
    };

    src.start(startAt);

    metrics.chunkCount += 1;
    metrics.totalPcmBytes += usable;
    if (metrics.firstChunkAt == null) {
      metrics.firstChunkAt = Date.now();
      metrics.firstChunkMs = metrics.firstChunkAt - metrics.startedAt;
      this._emitState('playing', this._activeSpeaker, this._activeName);
    }
    this._emitMetrics({ ...metrics });
  }
}

/**
 * 服务端驱动 TTS 的「纯订阅者」:连 WS /api/ws/audio 收 PCM → Web Audio 无缝排程播放。
 *
 * 架构翻转后,切句与合成都在后端做(见 backend/subsystems/tts_system/audio_broker.py):
 * 后端在该对话的 chat_v2 run 产出 token 时自己切句、调火山合成,按优先级单赢家裁决投递。
 *
 * 本模块同时负责：
 * - 携带本机 device_id 与聚焦 activate 上报（同类型多端/多标签不重叠播放）
 * - 断线退避重连与浏览器的 online 恢复
 * - channel_status 压制状态透传
 * - 本机麦克风互斥闸门：真实开麦瞬间停播当前朗读，开麦期间屏蔽并丢弃新朗读，关麦不积压补播，
 *   且不主动断连、不扰动其他设备选声。
 */

import {
  messageAudioController,
  getAudioOutputContextTime,
  resolveScheduledPcmPosition,
} from '../flops-chat-ui';

const _RECONNECT_DELAYS = [1000, 2000, 5000];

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
    onAudioSaved,
    onStateChange,
    onStatusChange,
    onPlaybackChange,
    onLiveSync,
  } = {}) {
    this.token = token || '';
    this.conversationId = conversationId || '';
    this.serverBaseUrl = serverBaseUrl || ''; // web 同源留空;desktop 传 Flops 根地址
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
    this._byteCarry = new Uint8Array(0); // 不足一个 int16 的尾字节
    this._playhead = 0;                  // 下一段音频应开始播放的 AudioContext 时间
    this._activeSources = new Set();
    this._currentRunId = null;           // 当前正在播放的段
    this._currentSegIdx = 0;
    this._scheduledChunks = [];          // 已排程的 PCM 块时间映射（抗欠载漂移 + 声卡输出延迟校准）
    this._burstPcmMs = 0;
    this._syncUnits = [];
    this._syncRafId = 0;
    this._audible = false;               // 当前 burst 是否允许出声（speak_start 锁存；开麦置 false）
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

  /** 窗口聚焦/可见时上报活跃，仅在同优先级网页标签/浏览器间切换胜出者。 */
  notifyActive() {
    this._send({ type: 'activate' });
  }

  /** 用户主动「停止」:静音当前已排程的音频,但保持订阅(后续 run 仍会播)。 */
  stopPlayback() {
    if (!this._wantConnected) return;
    this._haltPlayback();
  }

  /** 点击回复按钮上的停止图标：通知服务端 abort 本对话当前实时朗读，同时本地立即消音。 */
  stop() {
    if (this.conversationId && !this._suppressed) {
      this._send({ type: 'stop_playback', conversation_id: this.conversationId });
    }
    this._haltPlayback();
  }

  /** 仅当本端当前确在播报实时朗读时停止（供按需历史/选区播放互斥调用，绝不误伤被压制/他端）。 */
  stopIfPlaying() {
    if (this._playing || this._activeSources.size > 0) {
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
          conversationId: this._playing ? this.conversationId : '',
          runId: this._playing ? this._currentRunId : null,
        });
      } catch { /* ignore */ }
    }
    if (!this._playing) {
      this._stopSyncLoop();
      try {
        this.onLiveSync?.({ playing: false, conversationId: '', runId: null, segIdx: 0, timeMs: 0, units: [] });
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
      if (!this._playing || !this._audible || !this._audioCtx) {
        this._syncRafId = 0;
        return;
      }
      const outTime = getAudioOutputContextTime(this._audioCtx);
      while (
        this._scheduledChunks.length > 2 &&
        this._scheduledChunks[1].endCtxTime < outTime - 1.5
      ) {
        this._scheduledChunks.shift();
      }
      const pos = resolveScheduledPcmPosition(this._scheduledChunks, outTime);
      if (pos) {
        try {
          this.onLiveSync?.({
            playing: true,
            conversationId: this.conversationId,
            runId: this._currentRunId,
            segIdx: pos.segIdx,
            timeMs: pos.timeMs,
            units: this._syncUnits,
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
      // 关麦绝不把进行中的旧 burst 翻回 _audible=true（防止补播/半截续播），只等下一段新 speak_start。
      return;
    }
    const wasPlaying = this._playing || this._activeSources.size > 0;
    this._haltPlayback();
    // 仅当本端当前确为获胜且正在朗读的一方时，通知服务端释放本对话说话档，绝不误伤其他正在播报的设备。
    if (wasPlaying && !this._suppressed && this.conversationId) {
      this._send({ type: 'stop_playback', conversation_id: this.conversationId });
    }
  }

  _haltPlayback() {
    this._audible = false;
    this._burstEnded = true;
    this._stopSyncLoop();
    this._stopActiveSources();
    this._scheduledChunks = [];
    this._burstPcmMs = 0;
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
      // 4401 登录态失效不再盲目重连
      if (ev && ev.code === 4401) {
        this._wantConnected = false;
        this._setState('idle');
        return;
      }
      this._scheduleReconnect();
    };
  }

  _onWsMessage(ev) {
    if (typeof ev.data !== 'string') {
      this._enqueuePcm(ev.data); // ArrayBuffer:原始 PCM 音频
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
      if (suppressed && (this._playing || this._activeSources.size > 0)) {
        this._haltPlayback();
      }
      return;
    }
    if (msg.type === 'speak_start') {
      if (Number(msg.sample_rate) > 0) this._sampleRate = Number(msg.sample_rate);
      // 麦克风开启期间新产生的朗读：直接丢弃，不排程也不置播放态，关麦后不补播。
      if (isVoiceMicActive()) {
        this._audible = false;
        this._burstEnded = false;
        this._notifyPlayback(false);
        this._currentRunId = msg.run_id || null;
        return;
      }
      // 新段:若 run 变了,清掉旧排程(抢占/改口场景服务端已停旧段,这里保证客户端不叠音)
      if (this._currentRunId && msg.run_id && msg.run_id !== this._currentRunId) {
        this._stopActiveSources();
        this._syncUnits = [];
      }
      this._currentRunId = msg.run_id || null;
      this._currentSegIdx = Number.isFinite(Number(msg.seg)) ? Number(msg.seg) : 0;
      this._scheduledChunks = [];
      this._burstPcmMs = 0;
      this._syncUnits = this._syncUnits.filter((u) => Number(u.seg ?? 0) !== this._currentSegIdx);
      this._audible = true;
      this._burstEnded = false;
      this._notifyPlayback(true);
      return;
    }
    if (msg.type === 'speak_sync') {
      const units = Array.isArray(msg.units) ? msg.units : [];
      if (units.length > 0 && this._audible) {
        this._syncUnits = [...this._syncUnits, ...units];
        this._startSyncLoop();
      }
      return;
    }
    if (msg.type === 'speak_end') {
      this._burstEnded = true;
      if (this._activeSources.size === 0) {
        this._notifyPlayback(false);
      }
      return;
    }
    if (msg.type === 'audio_saved') {
      // 音频已 mp3+落库:通知上层给该 run 的消息注入 metadata.audio → 播放按钮即刻出现(不用刷新)
      if (this.onAudioSaved && msg.run_id) this.onAudioSaved(msg.run_id, msg.audio || null);
      return;
    }
  }

  /** 收到一段 PCM(ArrayBuffer),转 Float32 并排到播放时间线上 */
  _enqueuePcm(arrayBuffer) {
    if (!this._wantConnected || !this._audioCtx) return;
    if (!this._audible || isVoiceMicActive()) {
      this._byteCarry = new Uint8Array(0);
      return;
    }
    const incoming = new Uint8Array(arrayBuffer);
    const merged = new Uint8Array(this._byteCarry.length + incoming.length);
    merged.set(this._byteCarry, 0);
    merged.set(incoming, this._byteCarry.length);
    const usable = merged.length - (merged.length % 2); // int16 对齐
    this._byteCarry = merged.slice(usable);
    if (usable <= 0) return;

    const int16 = new Int16Array(merged.buffer, 0, usable / 2);
    const float32 = new Float32Array(int16.length);
    for (let i = 0; i < int16.length; i++) float32[i] = int16[i] / 0x8000;

    const ctx = this._audioCtx;
    if (ctx.state === 'suspended') {
      try { ctx.resume(); } catch { /* ignore */ }
    }
    const buffer = ctx.createBuffer(1, float32.length, this._sampleRate);
    buffer.getChannelData(0).set(float32);
    const src = ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(ctx.destination);

    const now = ctx.currentTime;
    if (this._playhead < now + 0.05) this._playhead = now + 0.05; // 首帧留点缓冲,防欠载
    const startAt = this._playhead;
    const endAt = startAt + buffer.duration;
    const pcmStartMs = this._burstPcmMs;
    const pcmEndMs = pcmStartMs + buffer.duration * 1000;
    this._burstPcmMs = pcmEndMs;
    this._scheduledChunks.push({
      segIdx: this._currentSegIdx,
      startCtxTime: startAt,
      endCtxTime: endAt,
      pcmStartMs,
      pcmEndMs,
    });
    if (this._syncUnits.length > 0) this._startSyncLoop();
    this._activeSources.add(src);
    src.onended = () => {
      this._activeSources.delete(src);
      if (this._burstEnded && this._activeSources.size === 0) {
        this._notifyPlayback(false);
      }
    };
    try { src.start(startAt); } catch { /* ctx 已关 */ }
    this._playhead = endAt;
  }

  _stopActiveSources() {
    for (const src of this._activeSources) {
      try { src.onended = null; src.stop(); } catch { /* ignore */ }
    }
    this._activeSources.clear();
    this._byteCarry = new Uint8Array(0);
    this._playhead = this._audioCtx ? this._audioCtx.currentTime : 0;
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

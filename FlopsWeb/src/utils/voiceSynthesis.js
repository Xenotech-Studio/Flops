/**
 * 服务端驱动 TTS 的「纯订阅者」:连 WS /api/ws/audio 收 PCM → Web Audio 无缝排程播放。
 *
 * 架构翻转后,切句与合成都在后端做(见 backend/tts_system/audio_broker.py):后端在该对话的
 * chat_v2 run 产出 token 时自己切句、调火山合成,把 PCM 扇给所有订阅者。本类只负责:订阅、
 * 收 PCM、按到达顺序排到播放时间线上。不再上行文本、不参与合成决策。
 *
 * 协议(见 backend/routers/tts.py 的 ws_audio):
 *   下行  {"type":"ready","sample_rate","format"} →
 *         {"type":"speak_start","run_id","sample_rate"} → 二进制 PCM 分片... →
 *         {"type":"speak_end","run_id"}
 *   run_id 做段级标签:新段(run_id 变化)开始时清掉旧排程,避免抢占/改口叠音。
 *
 * 用法:
 *   const sub = new VoiceAudioSubscriber({ token, conversationId });
 *   sub.connect();       // 建 WS + AudioContext(须在用户手势内调用,如开关点击)
 *   sub.disconnect();    // 断开:停播放 + 拆连接
 *
 * 下行音频默认 s16le PCM(单声道,采样率取 ready.sample_rate)。
 */

export class VoiceAudioSubscriber {
  constructor({ token, conversationId, serverBaseUrl, onAudioSaved } = {}) {
    this.token = token || '';
    this.conversationId = conversationId || '';
    this.serverBaseUrl = serverBaseUrl || ''; // web 同源留空;desktop 传 Flops 根地址
    this.onAudioSaved = typeof onAudioSaved === 'function' ? onAudioSaved : null; // (run_id, audio) => void
    this.state = 'idle'; // idle | connecting | open | closed

    this._ws = null;
    this._audioCtx = null;
    this._sampleRate = 24000;
    this._byteCarry = new Uint8Array(0); // 不足一个 int16 的尾字节
    this._playhead = 0;                  // 下一段音频应开始播放的 AudioContext 时间
    this._activeSources = new Set();
    this._currentRunId = null;           // 当前正在播放的段
  }

  connect() {
    if (this.state !== 'idle') return;
    this.state = 'connecting';
    try {
      this._audioCtx = new (window.AudioContext || window.webkitAudioContext)();
      if (this._audioCtx.state === 'suspended') {
        try { this._audioCtx.resume(); } catch { /* 首帧再试 */ }
      }
    } catch (e) {
      console.warn('[voiceAudio] AudioContext init failed:', e?.message || e);
      this.state = 'closed';
      return;
    }
    this._openWebSocket();
  }

  disconnect() {
    if (this.state === 'closed') return;
    this.state = 'closed';
    this._teardown();
  }

  /** 用户主动「停止」:静音当前已排程的音频,但保持订阅(后续 run 仍会播)。 */
  stopPlayback() {
    if (this.state === 'closed') return;
    this._stopActiveSources();
    this._currentRunId = null;
  }

  // -------------------- internal --------------------

  _openWebSocket() {
    let url;
    if (this.serverBaseUrl) {
      try {
        const u = new URL(this.serverBaseUrl);
        const wsProto = u.protocol === 'https:' ? 'wss:' : 'ws:';
        url = `${wsProto}//${u.host}/api/ws/audio?conversation_id=${encodeURIComponent(this.conversationId)}&access_token=${encodeURIComponent(this.token)}`;
      } catch {
        console.warn('[voiceAudio] bad serverBaseUrl:', this.serverBaseUrl);
        this.state = 'closed';
        return;
      }
    } else {
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      url = `${proto}//${window.location.host}/api/ws/audio?conversation_id=${encodeURIComponent(this.conversationId)}&access_token=${encodeURIComponent(this.token)}`;
    }
    let ws;
    try {
      ws = new WebSocket(url);
    } catch (e) {
      console.warn('[voiceAudio] WS open failed:', e?.message || e);
      this.state = 'closed';
      return;
    }
    ws.binaryType = 'arraybuffer';
    this._ws = ws;
    ws.onmessage = (ev) => this._onWsMessage(ev);
    ws.onerror = () => { /* 订阅者:连接失败不打扰,静默 */ };
    ws.onclose = () => {
      // 服务端关闭(如登录态失效)→ 就地收尾;开关仍开时由上层的重连策略处理(当前不自动重连)
      if (this.state !== 'closed') { this.state = 'closed'; this._teardown(); }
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
      if (this.state === 'connecting') this.state = 'open';
      if (Number(msg.sample_rate) > 0) this._sampleRate = Number(msg.sample_rate);
      return;
    }
    if (msg.type === 'speak_start') {
      if (Number(msg.sample_rate) > 0) this._sampleRate = Number(msg.sample_rate);
      // 新段:若 run 变了,清掉旧排程(抢占/改口场景服务端已停旧段,这里保证客户端不叠音)
      if (this._currentRunId && msg.run_id && msg.run_id !== this._currentRunId) {
        this._stopActiveSources();
      }
      this._currentRunId = msg.run_id || null;
      return;
    }
    if (msg.type === 'speak_end') {
      // 音频自然播完即可,无需额外处理;仅当 run 对得上时不清(让尾音播完)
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
    if (this.state === 'closed' || !this._audioCtx) return;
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
    const buffer = ctx.createBuffer(1, float32.length, this._sampleRate);
    buffer.getChannelData(0).set(float32);
    const src = ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(ctx.destination);

    const now = ctx.currentTime;
    if (this._playhead < now + 0.05) this._playhead = now + 0.05; // 首帧留点缓冲,防欠载
    const startAt = this._playhead;
    this._activeSources.add(src);
    src.onended = () => { this._activeSources.delete(src); };
    try { src.start(startAt); } catch { /* ctx 已关 */ }
    this._playhead = startAt + buffer.duration;
  }

  _stopActiveSources() {
    for (const src of this._activeSources) {
      try { src.onended = null; src.stop(); } catch { /* ignore */ }
    }
    this._activeSources.clear();
    this._byteCarry = new Uint8Array(0);
    this._playhead = this._audioCtx ? this._audioCtx.currentTime : 0;
  }

  _teardown() {
    this._stopActiveSources();
    const ctx = this._audioCtx;
    this._audioCtx = null;
    if (ctx && ctx.state !== 'closed') ctx.close().catch(() => {});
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
}

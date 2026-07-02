/**
 * 实时语音合成会话:文本 → WS /api/ws/tts(服务端中转火山)→ 流式 PCM → Web Audio 播放。
 *
 * 与 voiceDictation.js 对称,方向相反:那边是麦克风 PCM 上行收文本,这边是文本上行收 PCM。
 *
 * 协议(见 backend/routers/tts.py):
 *   上行  {"type":"text","text"}(可多次)、{"type":"finish"}、{"type":"cancel"}
 *   下行  {"type":"ready","sample_rate","format"} → 二进制 PCM 分片... →
 *         {"type":"sentence_start","text"} / {"type":"sentence_end"} → {"type":"done"}
 *
 * 用法:
 *   const s = new VoiceSynthesisSession({ token, onSentence, onDone, onError });
 *   await s.start();                 // 建 WS + AudioContext;ready 前发的文本先攒着
 *   s.speak('你好,');               // 流式喂文本(可边收 LLM 边喂)
 *   s.speak('很高兴见到你。');
 *   s.finish();                      // 文本发完,等音频播放完触发 onDone
 *   s.cancel();                      // 放弃:停播放 + 拆连接
 *
 * 下行音频默认为 s16le PCM(单声道,采样率取 ready.sample_rate),按到达顺序无缝排程播放。
 */

export class VoiceSynthesisSession {
  constructor({ token, onSentence, onDone, onError, onPlaybackStart } = {}) {
    this.token = token || '';
    this.onSentence = onSentence || (() => {}); // (text) => void,一句合成开始(可做字幕)
    this.onDone = onDone || (() => {});          // () => void,全部音频播放完毕
    this.onError = onError || (() => {});        // (message) => void
    this.onPlaybackStart = onPlaybackStart || (() => {}); // 第一帧音频即将出声
    this.state = 'idle'; // idle | starting | streaming | finishing | closed

    this._ws = null;
    this._wsReady = false;
    this._audioCtx = null;
    this._sampleRate = 24000;
    this._pendingText = [];       // ready 之前攒的文本
    this._finishQueued = false;
    this._byteCarry = new Uint8Array(0); // 不足一个 int16 的尾字节
    this._playhead = 0;           // 下一段音频应开始播放的 AudioContext 时间
    this._activeSources = new Set();
    this._pending = 0;            // 已排程但未播完的段数
    this._serverDone = false;     // 收到 {"type":"done"}
    this._firstAudio = false;
    this._doneTimer = null;
  }

  async start() {
    if (this.state !== 'idle') return;
    this.state = 'starting';
    try {
      this._audioCtx = new (window.AudioContext || window.webkitAudioContext)();
      if (this._audioCtx.state === 'suspended') {
        // 需在用户手势内调用 start();否则这里可能 resume 失败
        try { await this._audioCtx.resume(); } catch { /* 后续首帧再试 */ }
      }
    } catch (e) {
      this.state = 'closed';
      this.onError(`无法初始化音频播放:${e?.message || e}`);
      return;
    }
    this._openWebSocket();
  }

  /** 流式喂一段文本 */
  speak(text) {
    if (!text || this.state === 'closed' || this.state === 'finishing') return;
    if (this._wsReady) {
      this._wsSendJson({ type: 'text', text });
    } else {
      this._pendingText.push(text);
    }
  }

  /** 文本发完:等剩余音频播放完毕后触发 onDone */
  finish() {
    if (this.state !== 'streaming' && this.state !== 'starting') return;
    this.state = 'finishing';
    if (this._wsReady) {
      this._flushPending();
      this._wsSendJson({ type: 'finish' });
    } else {
      this._finishQueued = true;
    }
    // 兜底:15s 内没能自然收尾就强制结束
    this._doneTimer = setTimeout(() => this._finish(), 15000);
  }

  cancel() {
    if (this.state === 'closed') return;
    const ws = this._ws;
    this._teardown();
    this.state = 'closed';
    try {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'cancel' }));
        ws.close();
      }
    } catch { /* 拆除路径,忽略 */ }
  }

  // -------------------- internal --------------------

  _openWebSocket() {
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = `${proto}//${window.location.host}/api/ws/tts?access_token=${encodeURIComponent(this.token)}`;
    const ws = new WebSocket(url);
    ws.binaryType = 'arraybuffer';
    this._ws = ws;
    ws.onmessage = (ev) => this._onWsMessage(ev);
    ws.onerror = () => {
      if (this.state === 'starting' || this.state === 'streaming') {
        this._fail('语音合成服务连接失败');
      }
    };
    ws.onclose = (ev) => {
      if (this.state === 'starting' || this.state === 'streaming') {
        this._fail(ev.code === 4401 ? '登录态失效,请重新登录' : '语音合成连接中断');
      }
    };
  }

  _onWsMessage(ev) {
    if (typeof ev.data !== 'string') {
      this._enqueuePcm(ev.data); // ArrayBuffer:原始 PCM 音频
      return;
    }
    let msg;
    try {
      msg = JSON.parse(ev.data);
    } catch {
      return;
    }
    if (msg.type === 'ready') {
      this._wsReady = true;
      if (Number(msg.sample_rate) > 0) this._sampleRate = Number(msg.sample_rate);
      if (this.state === 'starting') this.state = 'streaming';
      for (const t of this._pendingText) this._wsSendJson({ type: 'text', text: t });
      this._pendingText = [];
      if (this._finishQueued) {
        this._wsSendJson({ type: 'finish' });
        this._finishQueued = false;
      }
      return;
    }
    if (msg.type === 'sentence_start') {
      this.onSentence(msg.text || '');
      return;
    }
    if (msg.type === 'sentence_end') {
      return;
    }
    if (msg.type === 'done') {
      this._serverDone = true;
      this._maybeFinish();
      return;
    }
    if (msg.type === 'error') {
      this._fail(`语音合成服务错误:${msg.message || msg.code || '未知'}`);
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
    if (!this._firstAudio) {
      this._firstAudio = true;
      try { this.onPlaybackStart(); } catch { /* ignore */ }
    }
    this._pending += 1;
    this._activeSources.add(src);
    src.onended = () => {
      this._activeSources.delete(src);
      this._pending -= 1;
      this._maybeFinish();
    };
    try { src.start(startAt); } catch { /* ctx 已关 */ }
    this._playhead = startAt + buffer.duration;
  }

  /** 服务端 done 且所有已排程音频都播完 → 收尾 */
  _maybeFinish() {
    if (this._serverDone && this._pending <= 0 && this.state !== 'closed') {
      this._finish();
    }
  }

  _flushPending() {
    for (const t of this._pendingText) this._wsSendJson({ type: 'text', text: t });
    this._pendingText = [];
  }

  _wsSendJson(obj) {
    try {
      if (this._ws?.readyState === WebSocket.OPEN) this._ws.send(JSON.stringify(obj));
    } catch { /* 关闭竞态,忽略 */ }
  }

  _finish() {
    if (this.state === 'closed') return;
    this._teardown();
    this.state = 'closed';
    this.onDone();
  }

  _fail(message) {
    if (this.state === 'closed') return;
    this._teardown();
    this.state = 'closed';
    this.onError(message);
  }

  _teardown() {
    if (this._doneTimer) {
      clearTimeout(this._doneTimer);
      this._doneTimer = null;
    }
    for (const src of this._activeSources) {
      try { src.onended = null; src.stop(); } catch { /* ignore */ }
    }
    this._activeSources.clear();
    this._pending = 0;
    const ctx = this._audioCtx;
    this._audioCtx = null;
    if (ctx && ctx.state !== 'closed') ctx.close().catch(() => {});
    const ws = this._ws;
    this._ws = null;
    this._wsReady = false;
    this._pendingText = [];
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

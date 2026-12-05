/**
 * 实时语音听写会话:麦克风 → 16k/16bit/mono PCM → WS /api/ws/asr(服务端中转火山)。
 *
 * 协议(见 backend/routers/asr.py):
 *   上行  二进制 PCM 分片(建议 200ms ≈ 6400 字节)、{"type":"finish"}、{"type":"cancel"}
 *   下行  {"type":"ready"} → {"type":"result","text",...,"last"} ... → {"type":"done"}
 *
 * 用法:
 *   const s = new VoiceDictationSession({ token, onResult, onDone, onError });
 *   await s.start();   // 申请麦克风 + 建立 WS;期间音频先攒着,ready 后冲刷
 *   s.stop();          // 说完了:停麦克风、发 finish,等最终 result(last=true)+done
 *   s.cancel();        // 放弃:发 cancel 并立即拆除
 */

import { acquireVoiceMicGuard, releaseVoiceMicGuard } from './voiceSynthesis.js';

const TARGET_SAMPLE_RATE = 16000;
const CHUNK_BYTES = 6400; // 200ms @ 16k/16bit/mono
let _micGuardSeq = 0;

const WORKLET_SOURCE = `
class FlopsAsrTap extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch && ch.length) this.port.postMessage(ch.slice(0));
    return true;
  }
}
registerProcessor('flops-asr-tap', FlopsAsrTap);
`;

/** Float32 [-1,1] → Int16,顺带从 fromRate 线性重采样到 16k */
function floatTo16kInt16(float32, fromRate) {
  if (fromRate === TARGET_SAMPLE_RATE) {
    const out = new Int16Array(float32.length);
    for (let i = 0; i < float32.length; i++) {
      const v = Math.max(-1, Math.min(1, float32[i]));
      out[i] = v < 0 ? v * 0x8000 : v * 0x7fff;
    }
    return out;
  }
  const ratio = fromRate / TARGET_SAMPLE_RATE;
  const outLen = Math.floor(float32.length / ratio);
  const out = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const pos = i * ratio;
    const i0 = Math.floor(pos);
    const i1 = Math.min(i0 + 1, float32.length - 1);
    const frac = pos - i0;
    const v = Math.max(-1, Math.min(1, float32[i0] * (1 - frac) + float32[i1] * frac));
    out[i] = v < 0 ? v * 0x8000 : v * 0x7fff;
  }
  return out;
}

export class VoiceDictationSession {
  constructor({ token, onResult, onDone, onError } = {}) {
    this.token = token || '';
    this.onResult = onResult || (() => {});
    this.onDone = onDone || (() => {});
    this.onError = onError || (() => {});
    this.state = 'idle'; // idle | starting | recording | finalizing | closed
    this.lastText = '';

    this._ws = null;
    this._wsReady = false;
    this._stream = null;
    this._audioCtx = null;
    this._sourceNode = null;
    this._tapNode = null;
    this._pendingBeforeReady = []; // ready 之前攒的 PCM ArrayBuffer
    this._byteCarry = new Uint8Array(0); // 不足一个 chunk 的尾巴
    this._doneTimer = null;
    this._micGuardId = `web-dictation-${++_micGuardSeq}`;
  }

  async start() {
    if (this.state !== 'idle') return;
    this.state = 'starting';
    // 开麦准备说话瞬间立即停止本机正在播放的朗读并屏蔽后续新朗读（不等 getUserMedia 完成）。
    acquireVoiceMicGuard(this._micGuardId);
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error('当前浏览器不支持麦克风采集(需 HTTPS)');
      }
      this._stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
    } catch (e) {
      this._teardown();
      this.state = 'closed';
      const denied = e && (e.name === 'NotAllowedError' || e.name === 'SecurityError');
      this.onError(denied ? '麦克风权限被拒绝' : `无法打开麦克风:${e?.message || e}`);
      return;
    }

    // WS 与音频管线并行建立;音频先攒,ready 后冲刷
    this._openWebSocket();
    try {
      await this._openAudioPipeline();
    } catch (e) {
      this._fail(`音频管线初始化失败:${e?.message || e}`);
      return;
    }
    if (this.state === 'starting') this.state = 'recording';
  }

  /** 说完了:停采集,把尾巴和 finish 发出去,等服务端回最终结果 */
  stop() {
    if (this.state !== 'recording' && this.state !== 'starting') return;
    this.state = 'finalizing';
    this._stopCapture();
    if (this._wsReady) {
      this._flushCarry();
      this._wsSendJson({ type: 'finish' });
    } else if (this._ws) {
      // 还没 ready 就停:等 ready 回调里补发(见 _onWsMessage)
      this._finishQueued = true;
    }
    // 兜底:8s 等不到 done 就按已有文本收尾
    this._doneTimer = setTimeout(() => this._finish(), 8000);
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
    const url = `${proto}//${window.location.host}/api/ws/asr?access_token=${encodeURIComponent(this.token)}`;
    const ws = new WebSocket(url);
    ws.binaryType = 'arraybuffer';
    this._ws = ws;
    ws.onmessage = (ev) => this._onWsMessage(ev);
    ws.onerror = () => {
      if (this.state === 'starting' || this.state === 'recording') {
        this._fail('听写服务连接失败');
      }
    };
    ws.onclose = (ev) => {
      if (this.state === 'starting' || this.state === 'recording') {
        this._fail(ev.code === 4401 ? '登录态失效,请重新登录' : '听写连接中断');
      }
    };
  }

  _onWsMessage(ev) {
    if (typeof ev.data !== 'string') return;
    let msg;
    try {
      msg = JSON.parse(ev.data);
    } catch {
      return;
    }
    if (msg.type === 'ready') {
      this._wsReady = true;
      for (const buf of this._pendingBeforeReady) this._ws?.send(buf);
      this._pendingBeforeReady = [];
      if (this._finishQueued) {
        this._flushCarry();
        this._wsSendJson({ type: 'finish' });
        this._finishQueued = false;
      }
      return;
    }
    if (msg.type === 'result') {
      if (typeof msg.text === 'string' && (msg.text || msg.last)) {
        this.lastText = msg.text;
        this.onResult(msg.text, Boolean(msg.last));
      }
      return;
    }
    if (msg.type === 'done') {
      this._finish();
      return;
    }
    if (msg.type === 'error') {
      this._fail(`识别服务错误:${msg.message || msg.code || '未知'}`);
    }
  }

  async _openAudioPipeline() {
    let ctx;
    try {
      ctx = new AudioContext({ sampleRate: TARGET_SAMPLE_RATE });
    } catch {
      ctx = new AudioContext(); // 浏览器不支持自定义采样率:用原生率,发送前重采样
    }
    this._audioCtx = ctx;
    if (ctx.state === 'suspended') {
      try { await ctx.resume(); } catch { /* 用户手势内调用,一般不会失败 */ }
    }
    this._sourceNode = ctx.createMediaStreamSource(this._stream);

    const onFloatChunk = (float32) => {
      if (this.state !== 'recording' && this.state !== 'starting') return;
      this._pushPcm(floatTo16kInt16(float32, ctx.sampleRate));
    };

    if (ctx.audioWorklet?.addModule) {
      const blobUrl = URL.createObjectURL(new Blob([WORKLET_SOURCE], { type: 'application/javascript' }));
      try {
        await ctx.audioWorklet.addModule(blobUrl);
      } finally {
        URL.revokeObjectURL(blobUrl);
      }
      const node = new AudioWorkletNode(ctx, 'flops-asr-tap', { numberOfOutputs: 0 });
      node.port.onmessage = (ev) => onFloatChunk(ev.data);
      this._sourceNode.connect(node);
      this._tapNode = node;
    } else {
      // 兜底:已废弃的 ScriptProcessor(旧 Safari);须接到 destination 才会触发回调,用 0 增益防回授
      const proc = ctx.createScriptProcessor(4096, 1, 1);
      proc.onaudioprocess = (ev) => onFloatChunk(ev.inputBuffer.getChannelData(0));
      const mute = ctx.createGain();
      mute.gain.value = 0;
      this._sourceNode.connect(proc);
      proc.connect(mute);
      mute.connect(ctx.destination);
      this._tapNode = proc;
    }
  }

  /** 攒字节,凑满 CHUNK_BYTES 发一片 */
  _pushPcm(int16) {
    const bytes = new Uint8Array(int16.buffer, int16.byteOffset, int16.byteLength);
    const merged = new Uint8Array(this._byteCarry.length + bytes.length);
    merged.set(this._byteCarry, 0);
    merged.set(bytes, this._byteCarry.length);
    let off = 0;
    while (merged.length - off >= CHUNK_BYTES) {
      this._sendAudio(merged.slice(off, off + CHUNK_BYTES).buffer);
      off += CHUNK_BYTES;
    }
    this._byteCarry = merged.slice(off);
  }

  _flushCarry() {
    if (this._byteCarry.length > 0) {
      this._sendAudio(this._byteCarry.slice(0).buffer);
      this._byteCarry = new Uint8Array(0);
    }
  }

  _sendAudio(arrayBuffer) {
    if (this._wsReady && this._ws?.readyState === WebSocket.OPEN) {
      this._ws.send(arrayBuffer);
    } else {
      this._pendingBeforeReady.push(arrayBuffer);
    }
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
    this.onDone(this.lastText);
  }

  _fail(message) {
    if (this.state === 'closed') return;
    this._teardown();
    this.state = 'closed';
    this.onError(message);
  }

  _stopCapture() {
    releaseVoiceMicGuard(this._micGuardId);
    try { this._stream?.getTracks().forEach((t) => t.stop()); } catch { /* ignore */ }
    try { this._tapNode?.disconnect(); } catch { /* ignore */ }
    try { this._sourceNode?.disconnect(); } catch { /* ignore */ }
    if (this._tapNode?.port) this._tapNode.port.onmessage = null;
    const ctx = this._audioCtx;
    this._audioCtx = null;
    if (ctx && ctx.state !== 'closed') ctx.close().catch(() => {});
  }

  _teardown() {
    if (this._doneTimer) {
      clearTimeout(this._doneTimer);
      this._doneTimer = null;
    }
    this._stopCapture();
    const ws = this._ws;
    this._ws = null;
    this._wsReady = false;
    this._pendingBeforeReady = [];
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

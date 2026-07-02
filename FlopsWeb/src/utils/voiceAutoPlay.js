/**
 * LLM 流式回复自动转语音的「驱动器」:收 token → 按标点切句 → 逐句喂 TTS 流式播放。
 *
 * 包一层 voiceSynthesis.js(VoiceSynthesisSession),把「LLM 一个 token 一个 token 地吐」
 * 转成「凑满一句就 speak() 一句」,从而低延迟地边生成边朗读(见双向流式说明:
 * 文本按句触发合成,末句用 finish() 收尾)。
 *
 * 用法(一次回复 = 一个实例):
 *   const ap = new VoiceAutoPlay({ token });
 *   ap.feedToken('你好');          // 每收到一个 LLM token 就喂(可含多句/半句)
 *   ap.feedToken('，很高兴');
 *   ap.feedToken('见到你。');       // 凑满「你好，很高兴见到你。」→ speak()
 *   ap.flush();                     // 流结束:把残余半句也 speak() 掉,再 finish()
 *   ap.dispose();                   // 取消/卸载:立刻停播放并拆连接
 *
 * 设计约束(试点功能):
 *   - 任何 TTS 侧异常都必须静默,绝不能冒泡影响文字流式显示 → 全程 try/catch。
 *   - session 懒启动:第一个非空 token 到来才建 WS/AudioContext,省得空回合也连。
 */

import { VoiceSynthesisSession } from './voiceSynthesis.js';

// 切句标点:中英句末 + 逗号/分号 + 换行。命中即把「到此为止」的整句送去合成,
// 尾巴留在 buffer 里等后续 token(逗号也切,是为压低首帧延迟,服务端仍会自行整句合成)。
const BOUNDARY_CHARS = new Set(['。', '！', '？', '!', '?', '，', ',', '；', ';', '…', '\n']);

export class VoiceAutoPlay {
  constructor({ token } = {}) {
    this.token = token || '';
    this._session = null;
    this._buf = '';
    this._started = false;
    this._finished = false; // 已 flush 或已因错误停用:不再接收 token
    this._disposed = false; // 已 dispose:彻底停用
  }

  /** 是否还在接收 token(未 flush、未 dispose、未因错误停用)。 */
  isActive() {
    return !this._finished && !this._disposed;
  }

  /** 喂一个 LLM token(可为半句/多句)。凑满整句即 speak()。 */
  feedToken(text) {
    if (this._disposed || this._finished || !text) return;
    try {
      this._ensureStarted();
      if (!this._session) return; // 启动失败:静默丢弃
      this._buf += text;
      const idx = this._lastBoundaryIndex(this._buf);
      if (idx >= 0) {
        const complete = this._buf.slice(0, idx + 1);
        this._buf = this._buf.slice(idx + 1);
        this._speak(complete);
      }
    } catch (e) {
      console.warn('[voiceAutoPlay] feedToken failed:', e?.message || e);
    }
  }

  /** 流正常结束:把残余半句也送去合成,并通知 TTS 收尾(音频会自然播完)。 */
  flush() {
    if (this._disposed || this._finished) return;
    this._finished = true;
    try {
      const tail = this._buf;
      this._buf = '';
      if (tail.trim()) this._speak(tail);
      this._session?.finish();
    } catch (e) {
      console.warn('[voiceAutoPlay] flush failed:', e?.message || e);
    }
  }

  /** 取消/卸载:立刻停播放、拆连接。 */
  dispose() {
    if (this._disposed) return;
    this._disposed = true;
    this._finished = true;
    this._buf = '';
    try {
      this._session?.cancel();
    } catch (e) {
      console.warn('[voiceAutoPlay] dispose failed:', e?.message || e);
    }
    this._session = null;
  }

  // -------------------- internal --------------------

  _ensureStarted() {
    if (this._started) return;
    this._started = true;
    try {
      this._session = new VoiceSynthesisSession({
        token: this.token,
        onError: (msg) => {
          // TTS 侧出错:停用本实例,但绝不影响文字显示
          console.warn('[voiceAutoPlay] tts error:', msg);
          this._finished = true;
          this._buf = '';
          this._session = null;
        },
      });
      // start() 是异步的;此前调用的 speak() 会被 VoiceSynthesisSession 内部攒着,ready 后冲刷
      Promise.resolve(this._session.start()).catch((e) => {
        console.warn('[voiceAutoPlay] tts start failed:', e?.message || e);
        this._finished = true;
        this._session = null;
      });
    } catch (e) {
      console.warn('[voiceAutoPlay] tts init failed:', e?.message || e);
      this._session = null;
    }
  }

  _speak(text) {
    const t = (text || '').trim();
    if (!t || !this._session) return;
    try {
      this._session.speak(t);
    } catch (e) {
      console.warn('[voiceAutoPlay] speak failed:', e?.message || e);
    }
  }

  _lastBoundaryIndex(s) {
    for (let i = s.length - 1; i >= 0; i--) {
      if (BOUNDARY_CHARS.has(s[i])) return i;
    }
    return -1;
  }
}

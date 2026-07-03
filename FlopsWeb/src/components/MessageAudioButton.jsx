import { useRef, useState, useCallback, useEffect } from 'react';
import { getCachedKConv, aesGcmDecrypt } from '../flops-chat-ui';

/**
 * 助手消息的语音回放按钮：服务端 TTS 把该回复合成的 mp3 传到 COS，信息存在
 * message.metadata.audio = { segments:[url...], encrypted:bool, format:'mp3', sample_rate }。
 * 一个 run 可能多段（按 burst 顺序），点击顺序播放。
 *
 * 加密对话（encrypted=true）：segment 是用本对话 K_conv 加密后的 blob（nonce||ct||tag）。
 * 客户端下载后用本地缓存的 K_conv（getCachedKConv(convId)）解密成 mp3 再播——K_conv 只在前端，
 * 从不发给服务器；服务器落 COS 的是密文。非加密对话直接播 URL。
 */
export default function MessageAudioButton({ audio, conversationId }) {
  const segments = Array.isArray(audio?.segments) ? audio.segments : [];
  const encrypted = Boolean(audio?.encrypted);
  const [playing, setPlaying] = useState(false);
  const audioRef = useRef(null);
  const objUrlRef = useRef(null);
  const idxRef = useRef(0);
  const genRef = useRef(0); // 播放代际：stop / 重播时自增，让在途的 async fetch/解密作废

  const cleanup = useCallback(() => {
    const a = audioRef.current;
    if (a) {
      try { a.pause(); a.onended = null; a.onerror = null; a.src = ''; } catch { /* ignore */ }
    }
    audioRef.current = null;
    if (objUrlRef.current) {
      try { URL.revokeObjectURL(objUrlRef.current); } catch { /* ignore */ }
      objUrlRef.current = null;
    }
  }, []);

  const stop = useCallback(() => {
    genRef.current += 1;
    idxRef.current = 0;
    cleanup();
    setPlaying(false);
  }, [cleanup]);

  // 卸载时停播，避免切会话后旧音频还在响
  useEffect(() => stop, [stop]);

  const playFrom = useCallback(async (i, gen) => {
    if (gen !== genRef.current) return;                 // 已被 stop / 新一轮取代
    if (i >= segments.length) { stop(); return; }
    idxRef.current = i;
    cleanup();                                          // 清上一段的 audio / objectURL

    let src = segments[i];
    if (encrypted) {
      const kConv = getCachedKConv(conversationId);
      if (!kConv) { stop(); return; }                   // 没 K_conv → 解不了，静默停
      try {
        const resp = await fetch(segments[i]);
        const buf = new Uint8Array(await resp.arrayBuffer());
        if (gen !== genRef.current) return;             // fetch 期间被停
        const mp3 = aesGcmDecrypt(buf, kConv);          // → Uint8Array（明文 mp3）
        src = URL.createObjectURL(new Blob([mp3], { type: 'audio/mpeg' }));
        objUrlRef.current = src;
      } catch {
        playFrom(i + 1, gen);                           // 本段解密/下载失败 → 跳下一段
        return;
      }
    }
    if (gen !== genRef.current) {                        // 解密后又被停
      if (objUrlRef.current) { try { URL.revokeObjectURL(objUrlRef.current); } catch { /* ignore */ } objUrlRef.current = null; }
      return;
    }
    const a = new Audio(src);
    audioRef.current = a;
    a.onended = () => playFrom(idxRef.current + 1, gen); // 本段完 → 下一段
    a.onerror = () => playFrom(idxRef.current + 1, gen); // 某段挂了也别卡住
    a.play().then(() => { if (gen === genRef.current) setPlaying(true); }).catch(() => stop());
  }, [segments, encrypted, conversationId, cleanup, stop]);

  const toggle = useCallback(() => {
    if (playing) { stop(); return; }
    const gen = genRef.current + 1;
    genRef.current = gen;
    playFrom(0, gen);
  }, [playing, stop, playFrom]);

  if (segments.length === 0) return null;

  return (
    <button
      type="button"
      className="message-audio-btn"
      onClick={toggle}
      title={playing ? '停止播放' : '播放语音'}
      aria-label={playing ? '停止播放' : '播放语音'}
      style={{
        display: 'inline-flex', alignItems: 'center', gap: 4,
        marginTop: 6, padding: '2px 10px', fontSize: 12, lineHeight: 1.6,
        border: '1px solid var(--border-color, #d0d0d0)', borderRadius: 12,
        background: 'transparent', color: 'inherit', cursor: 'pointer', opacity: 0.8,
      }}
    >
      <span aria-hidden="true">{playing ? '⏹' : '▶'}</span>
      <span>语音</span>
    </button>
  );
}

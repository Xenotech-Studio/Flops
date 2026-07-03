import { useRef, useState, useCallback, useEffect } from 'react';

/**
 * 助手消息的语音回放按钮：服务端 TTS 把该回复合成的 mp3 传到 COS，URL 存在
 * message.metadata.audio.segments（一个 run 可能多段，按 burst 顺序）。点击顺序播放各段。
 */
export default function MessageAudioButton({ segments }) {
  const [playing, setPlaying] = useState(false);
  const audioRef = useRef(null);
  const idxRef = useRef(0);

  const stop = useCallback(() => {
    const a = audioRef.current;
    if (a) {
      try { a.pause(); a.onended = null; a.onerror = null; a.src = ''; } catch { /* ignore */ }
    }
    audioRef.current = null;
    idxRef.current = 0;
    setPlaying(false);
  }, []);

  // 卸载时停播，避免 URL 播放泄漏到别的会话
  useEffect(() => stop, [stop]);

  const playFrom = useCallback((i) => {
    if (!Array.isArray(segments) || i >= segments.length) { stop(); return; }
    idxRef.current = i;
    const a = new Audio(segments[i]);
    audioRef.current = a;
    a.onended = () => playFrom(idxRef.current + 1);   // 本段完 → 下一段
    a.onerror = () => playFrom(idxRef.current + 1);   // 某段挂了也别卡住，跳过
    a.play().then(() => setPlaying(true)).catch(() => stop());
  }, [segments, stop]);

  const toggle = useCallback(() => {
    if (playing) stop();
    else playFrom(0);
  }, [playing, stop, playFrom]);

  if (!Array.isArray(segments) || segments.length === 0) return null;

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

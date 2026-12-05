import { Volume2, VolumeX } from 'lucide-react';
import './VoiceToggleButton.css';

function describeSuppressor(suppressedBy) {
  switch (suppressedBy) {
    case 'mobile_broadcast':
      return '手机播报模式正在发声';
    case 'mobile_single':
      return '手机端正在朗读';
    case 'desktop':
      return '桌面端正在朗读';
    case 'web':
      return '其他网页标签正在朗读';
    default:
      return '其他设备正在朗读';
  }
}

/**
 * 本机语音朗读开关：对话 header 里三点菜单左侧的功能按钮。
 * 仅控制当前浏览器是否启用朗读（不跨设备同步）；开启后进入智能选声机制，同一时刻仅由一台设备发声。
 */
export default function VoiceToggleButton({
  enabled,
  suppressed = false,
  suppressedBy = '',
  connState = 'idle',
  onToggle,
}) {
  const isDisconnected = enabled && connState === 'disconnected';
  const isConnecting = enabled && connState === 'connecting';
  const isSuppressed = enabled && suppressed && !isDisconnected && !isConnecting;
  const suppressorDesc = describeSuppressor(suppressedBy);
  const title = !enabled
    ? '本机朗读：关（点击开启，仅影响当前浏览器）'
    : isDisconnected
      ? '本机朗读服务暂不可用，正在重连…（点击关闭）'
      : isConnecting
        ? '本机朗读连接中…（点击关闭）'
        : isSuppressed
          ? `本机朗读：开（${suppressorDesc}，本机暂不发声；点击关闭）`
          : '本机朗读：开（点击关闭，仅影响当前浏览器）';
  const ariaLabel = !enabled
    ? '本机朗读已关闭，点击开启'
    : isDisconnected
      ? '本机朗读已开启，但语音服务暂不可用，正在重连，点击关闭'
      : isConnecting
        ? '本机朗读已开启，正在连接语音服务，点击关闭'
        : isSuppressed
          ? `本机朗读已开启，${suppressorDesc}，本机暂不发声，点击关闭`
          : '本机朗读已开启，点击关闭';

  return (
    <button
      type="button"
      className={`voice-toggle-btn${enabled ? '' : ' is-off'}${isSuppressed ? ' is-suppressed' : ''}${isConnecting ? ' is-connecting' : ''}${isDisconnected ? ' is-disconnected' : ''}`}
      onClick={onToggle}
      aria-pressed={enabled}
      aria-label={ariaLabel}
      title={title}
    >
      {enabled ? (
        <Volume2 size={18} strokeWidth={2} aria-hidden />
      ) : (
        <VolumeX size={18} strokeWidth={2} aria-hidden />
      )}
    </button>
  );
}

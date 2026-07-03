import { Volume2, VolumeX } from 'lucide-react';
import './VoiceToggleButton.css';

/**
 * 语音合成开关：对话 header 里三点菜单左侧的功能按钮。
 * 开启时连服务端音频订阅 WS，自动播放后端合成的 LLM 回复语音（见 utils/voiceSynthesis.js）；
 * 关闭时断开、只显示文字。状态由父层持有（后端偏好跨端同步 + localStorage 兜底，默认关闭），
 * 此处仅负责展示与点击回调。
 *
 * @param {object} props
 * @param {boolean} props.enabled — 当前是否开启
 * @param {() => void} props.onToggle — 点击切换
 */
export default function VoiceToggleButton({ enabled, onToggle }) {
  return (
    <button
      type="button"
      className={`voice-toggle-btn${enabled ? '' : ' is-off'}`}
      onClick={onToggle}
      aria-pressed={enabled}
      aria-label={enabled ? '语音播放已开启，点击关闭' : '语音播放已关闭，点击开启'}
      title={enabled ? '语音播放：开（点击关闭）' : '语音播放：关（点击开启）'}
    >
      {enabled ? (
        <Volume2 size={18} strokeWidth={2} aria-hidden />
      ) : (
        <VolumeX size={18} strokeWidth={2} aria-hidden />
      )}
    </button>
  );
}

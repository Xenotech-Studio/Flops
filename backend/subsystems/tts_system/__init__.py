"""火山引擎豆包语音合成大模型(双向流式 TTS)接入与 /api/ws/tts 中转。

- volc_protocol: WebSocket 二进制帧的打包/解析(纯函数,可离线单测)
- volc_client:   与火山引擎的流式会话(建连、发文本、收音频事件)
- voices:        官方豆包音色目录与账号级 tts_speaker 偏好解析
- 客户端协议见 api.py 模块 docstring

与 asr_system 对称,方向相反:ASR 发音频收文本,TTS 发文本收音频。
账号复用:优先使用 VOLC_TTS_API_KEY（新版 X-Api-Key）；未单独配置 VOLC_TTS_* 时回退复用 VOLC_ASR_API_KEY，
仍保留旧版 VOLC_TTS_APP_KEY / VOLC_TTS_ACCESS_KEY（及 VOLC_ASR_*）作为紧急回滚。
"""
from subsystems.tts_system.voices import (
    OFFICIAL_DOUBAO_VOICES,
    TTS_SPEAKER_PREF_KEY,
    TTSVoice,
    build_voices_payload,
    get_available_voices,
    normalize_speaker,
    read_user_preferred_speaker,
    resolve_user_tts_settings,
)

__all__ = [
    "OFFICIAL_DOUBAO_VOICES",
    "TTS_SPEAKER_PREF_KEY",
    "TTSVoice",
    "build_voices_payload",
    "get_available_voices",
    "normalize_speaker",
    "read_user_preferred_speaker",
    "resolve_user_tts_settings",
]

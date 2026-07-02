"""火山引擎豆包语音合成大模型(双向流式 TTS)接入与 /api/ws/tts 中转。

- volc_protocol: WebSocket 二进制帧的打包/解析(纯函数,可离线单测)
- volc_client:   与火山引擎的流式会话(建连、发文本、收音频事件)
- 客户端协议见 routers/tts.py 模块 docstring

与 asr_system 对称,方向相反:ASR 发音频收文本,TTS 发文本收音频。
账号复用:未单独配置 VOLC_TTS_* 时,App Key / Access Key 回退到 ASR 的 VOLC_ASR_*。
"""

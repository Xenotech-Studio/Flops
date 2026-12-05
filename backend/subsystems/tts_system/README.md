# tts_system —— 语音合成

实时语音合成中转（火山引擎豆包双向流式，`volc_client.py` / `volc_protocol.py`）；官方音色目录与账号级
`tts_speaker` 偏好解析（`voices.py`）；服务端驱动的音频调度
（`audio_broker.py`：hub + FIFO + 懒合成器，由 agent 的 run 逐 token 喂流，前端只订阅）；音频落库（`audio_persist.py`：
PCM → mp3 → COS → 挂到 assistant 消息）。

依赖：框架 crypto、infra。落库要碰的会话存储由 server.py 注入（`audio_persist.configure`），本包不 import agent 层。
端点：`GET /api/tts/voices`、`WS /api/ws/audio`、`/api/ws/audio/global`、`/api/ws/tts`。

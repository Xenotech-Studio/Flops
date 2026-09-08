"""火山引擎豆包流式语音识别(sauc bigmodel)接入与 /api/ws/asr 中转。

- volc_protocol: WebSocket 二进制帧的打包/解析(纯函数,可离线单测)
- volc_client:   与火山引擎的流式会话(连接、发音频、收识别事件)
- 客户端协议见 routers/asr.py 模块 docstring
"""

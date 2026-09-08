# asr_system —— 语音输入

实时语音识别中转（火山引擎豆包流式识别，`volc_client.py` / `volc_protocol.py`）、跨设备语音输入的控制面
（`remote_mic.py`：电脑长按 mic 邀请手机收音，经 presence 找设备、经 push 与 inbox 通知）、开发用录音机存储（`dev_recorder.py`）。

依赖：infra、subsystems.auth_system / presence / push / inbox。
端点：`WS /api/ws/asr`；`/api/remote_mic/*`；`/api/dev/recordings*`。
存储：远程听写会话与邀请记录在 Redis（键前缀见各文件）。

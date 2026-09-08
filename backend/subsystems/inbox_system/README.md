# inbox_system —— 侧栏 inbox SSE

同一用户所有侧栏长连的广播。广播本体（`/api/inbox/*` SSE 端点与订阅表）还在 server.py，本包目前只有各包投递用的
槽位（`emitters.py`：侧栏刷新、远程听写、远程麦克风邀请），server.py 在 startup 注入实现。拆 server.py 时本体迁入。

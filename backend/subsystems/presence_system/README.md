# presence_system —— 设备在线目录

账户下每台设备一条独立 Redis key（`flops:presence:{user}:{device}`）的在线目录：`ping` / `leave` 心跳与下线、
设备列表、APNs token 合并。remote_mic 与 push 靠它找设备。

依赖：infra、subsystems.auth_system。端点：`/api/beacon/ping`、`/api/beacon/leave`、`/api/beacon/devices`。

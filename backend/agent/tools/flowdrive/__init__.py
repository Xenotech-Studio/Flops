"""FlowDrive：Flops 侧网盘元数据代理与 Agent 工具封装。

- 元数据代理：`tools/flowdrive/proxy_routes.py`（控制面 ls 等）。
- Agent 工具：`local_flowdrive_download` 注册在 `server.py::LOCAL_EXECUTOR_TOOLS`，
  归属包 `/tools/flowdrive`；调度走 `local_*` 路由 → 执行端 Core，最终调
  `runtime_service.flowdrive_download`，与 CLI `flops drive download` 共享解析与下载实现。
"""

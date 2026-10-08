# 本地执行端工具（local_*）超时说明

本文梳理 Flops **云端服务端**与 **Desktop 本地执行端（python_core）**之间，通过 WebSocket 下发 `run_tool` 时的超时策略与代码位置，便于排查「命令还没跑完就 Timeout」等问题。

---

## 1. 调用链概览

```
LLM / 工具测试 API
    → server.py execute_tool（仅聊天）或 /api/tools/test（测试页）
    → 对 local_*：解析 arguments →（仅聊天）_apply_llm_default_timeouts_for_local_tools
    → _tool_wait_timeout_seconds（算服务端等 WS 的最长秒数）
    → _send_run_tool_and_wait_stream：发 run_tool，在 deadline 内等 result / stream_chunk
    → Desktop ExecutorRemote WebSocket 收到 run_tool
    → RuntimeService._run_local_tool_task → exec_workspace_command / run_cursor_agent / …
```

**要点**：超时分为两层——**服务端等执行端回包**（`asyncio.wait_for`）与**执行端进程内**（shell 循环、`local_cursor_agent` 的 idle / 总时长）。两层都受「工具 arguments 里的秒数」与「缺省规则」约束，并共用 **86400 秒（24h）** 作为全链路硬上限。

---

## 2. 常量（与代码对齐）

| 名称 | 值 | 位置 | 含义 |
|------|-----|------|------|
| `TOOL_TIMEOUT_CAP_SECONDS` | 86400 | `server.py` | 服务端计算等待时长时的上限；其它 `local_*` 无独立超参时，服务端直接等这么久。 |
| `TOOL_TIMEOUT_LLM_DEFAULT_SECONDS` | 3600 | `server.py` | **仅聊天 LLM 路径**：模型未传特定字段时写入 arguments 的默认秒数。 |
| `_TOOL_TIMEOUT_CAP_SEC` | 86400 | `FlopsDesktop/python_core/shared/service/runtime_service.py` | 执行端：有「时长类」字段但缺省/非法/≤0 时，对 **命令时长**与 **stream idle** 采用的一天上限。 |

---

## 3. 两条入口：聊天 LLM vs 工具测试 API

| 入口 | 是否注入 LLM 默认 | 说明 |
|------|-------------------|------|
| `execute_tool`（聊天里模型调 local_*） | **是** | 在发 WS 前调用 `_apply_llm_default_timeouts_for_local_tools`。 |
| `POST /api/tools/test`、`/api/tools/test/stream` | **否** | 直接使用请求体里的 `arguments`，不经过上述函数。 |

### 3.1 `_apply_llm_default_timeouts_for_local_tools`（仅聊天）

- **`local_exec_command`**：`timeout_seconds` 为 `None`（含 JSON `null`、未出现该键）→ 设为 **3600**。
- **`local_cursor_agent`**：仅当 `stream_idle_timeout_seconds` 为 `None` → 设为 **3600**；**不**自动改 `timeout_seconds`（总时长仍为「未传则 0 = 不限制」，见下）。

### 3.2 工具 Schema 给模型的文案建议（非强制）

在 `server.py` 的 `LOCAL_EXECUTOR_TOOLS` 中约定：

- 短时：建议 **180** 秒。
- 较长任务：建议 **3600** 秒（1 小时）。
- `local_exec_command`：模型不填 `timeout_seconds` 时，由系统在聊天路径补 **3600**。
- `local_cursor_agent`：模型不填 `stream_idle_timeout_seconds` 时，由系统在聊天路径补 **3600**。

---

## 4. 服务端：`_tool_wait_timeout_seconds`

**作用**：决定 `_send_run_tool_and_wait_stream` 里 **`asyncio.wait_for` 的 deadline**，超时会返回 `{"success": false, "error": "Timeout (<秒数>s)"}`（字符串里的数字即本次计算出的等待上限）。

### 4.1 `local_exec_command`

- 从 `arguments.timeout_seconds` 读取；缺省、空字符串、无法解析、≤0 → 按 **86400** 参与计算（与「测试 API 不传超时」一致）。
- 有效正整数 → 夹在 **1～86400**。

### 4.2 `local_cursor_agent`

- **`timeout_seconds`**：缺省/空/非法 → 视为 **0**（表示不按总时长截断，仅由执行端逻辑处理）；解析成功则夹在 **1～86400**，参与「有效总时长」`total_eff`；若为 0，则 `total_eff` 取 **86400**（用于服务端等待足够久，避免子进程还在跑服务端先断）。
- **`stream_idle_timeout_seconds`**：缺省/空/非法 → **86400**；否则 **1～86400**。
- 服务端等待秒数：`min(86400, max(idle_f, total_eff))`。

### 4.3 其它 `local_*`（列目录、读文件、写文件、编辑、`local_detect_run_summary`、`local_cursor_agent_list_sessions` 等）

- Schema 中**无**独立超时参数。
- 服务端等待固定按 **86400** 秒计（仍受执行端实际耗时影响；执行端若很快返回，不会等满 24h）。

---

## 5. 服务端：WebSocket `_send_run_tool_and_wait_stream`

- 使用上一节算出的 `timeout_seconds` 作为**单次任务**从发 `run_tool` 到收到 `type: result` 的最长等待时间。
- 超时错误文案：`Timeout ({timeout_seconds}s)` —— 若用户看到类似 **`Timeout (180.0s)`** 且数值较小，说明当时传入的等待上限就是该值（旧版本曾为 120/180 等；当前逻辑以本节与常量为准）。

---

## 6. 执行端：`RuntimeService`（python_core）

### 6.1 `local_exec_command` → `exec_workspace_command`

- 使用 `_executor_timeout_seconds(payload.get("timeout_seconds"))`：
  - `None`、空串、非法、`≤0` → **86400**。
  - 否则 **1～86400**。
- 子进程运行超过该秒数会 `terminate`，并返回 **504**（`Command timed out after …`）。

**与聊天路径的配合**：模型未传超时时会先被补成 **3600**，故执行端通常收到 **3600**；测试 API 不传则执行端为 **86400**。

### 6.2 `local_cursor_agent` → `run_cursor_agent`

- **`stream_idle_timeout_seconds`**：`_executor_timeout_seconds(...)`，规则同 6.1（缺省 → **86400**；聊天路径若已补 **3600** 则为 **3600**）。
- **`timeout_seconds`（总时长）**：`_cursor_agent_total_cap_seconds(...)`：
  - 未传/空/非法 → **0**（不按总时长截断）。
  - 否则 **0～86400**；**0** 表示无总时长上限，仅受 stream idle 与进程结束影响。

循环中任一条件满足会结束等待：`stream_idle` 超时、`max_total_seconds > 0` 且已运行超过该值、进程退出、用户取消。

---

## 7. 不在本文范围内的超时

以下与「local_* WebSocket 工具」**不是同一条链路**，勿混淆：

- **敏感命令复核**等其它工具自带的 `timeout_seconds`（见 `server.py` 其它 tool 定义）。
- **`ClientRemote.send_chat` / `iter_chat_events`** 里 `urllib` 的 `timeout`（远程会话 SSE，与本地执行端无关）。
- **Cursor IDE / 其它客户端**自身对 Shell 的等待上限（不属于 Flops 仓库）。

---

## 8. 排查建议

1. **先区分错误来源**：`Timeout (Ns)` 且来自服务端 → 查 `_tool_wait_timeout_seconds` 与当时 `arguments`；`504 Command timed out` → 查执行端 `exec_workspace_command` / `run_cursor_agent` 收到的秒数。
2. **聊天里跑长命令**：确认模型是否传了较小的 `timeout_seconds`；未传时应为 **3600**（聊天路径）。
3. **工具测试页**：未传超时则服务端与执行端均可长达 **86400**，若仍很快失败，查网络/WS/执行端是否掉线。

---

## 9. 相关源码路径

| 模块 | 路径 |
|------|------|
| 常量、LLM 默认注入、服务端等待计算、WS 发送 | `server.py`（`execute_tool`、`_apply_llm_default_timeouts_for_local_tools`、`_tool_wait_timeout_seconds`、`_send_run_tool_and_wait_stream`、`LOCAL_EXECUTOR_TOOLS`） |
| 工具测试 API | `server.py`（`/api/tools/test`、`/api/tools/test/stream`） |
| 执行端超时与 Cursor Agent 循环 | `FlopsDesktop/python_core/shared/service/runtime_service.py`（`_executor_timeout_seconds`、`_cursor_agent_total_cap_seconds`、`exec_workspace_command`、`run_cursor_agent`） |
| WS 收到 `run_tool` 后分发 | `FlopsDesktop/python_core/shared/service/runtime_service.py`（`_handle_ws_run_tool`、`_run_local_tool_task`） |

修改超时策略时，请**同时核对** `server.py` 与 `runtime_service.py` 中的常量与分支，避免两端语义再次分叉。

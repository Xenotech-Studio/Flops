# `local_exec_command` Env Profile（conda / venv 服务端包装）

`local_exec_command` 工具支持可选 **env profile** 参数：`conda_env` / `conda_prefix` / `venv`。
Agent 传入其一，服务端会在把命令发给执行端之前，自动把 `command` 包装进对应的环境激活语法。
包装**完全在云端服务端**完成，执行端收到的 `run_tool` payload 仍是老字段，因此**旧版 FlopsDesktop executor core 无需升级**即可享受这套能力。

> 本文描述「设计事实」。若实现与本文不符，以 `server.py` 为准，并请同步更新本文。

---

## 1. 设计目标

1. 让聊天 agent 不用在 `command` 里手写 `conda activate xxx && ...` / `source .../activate && ...`；
   直接通过结构化字段声明想要的运行环境，引号/转义/OS 分支由服务端统一处理。
2. **向前兼容**：不依赖执行端新增字段或新能力位（capability），对任意历史版本 executor core 都立即可用。
3. **不绕过安全审查**：包装后的 `command` 仍进入 cmd.exe 拦截、敏感命令扫描、双检审核流。

---

## 2. 工具参数（schema 层）

在 `server.py` 的 `LOCAL_EXECUTOR_TOOLS[0]`（`local_exec_command`）里新增三个**互斥**可选字段：

| 字段 | 含义 | 包装后 command 形态 |
|------|------|----------------------|
| `conda_env` | conda 环境名（如 `torch2`） | `conda run -n "<env>" --no-capture-output <cmd>` |
| `conda_prefix` | conda 环境目录的绝对路径 | `conda run -p "<prefix>" --no-capture-output <cmd>` |
| `venv` | Python venv 目录路径 | Unix：`. '<venv>/bin/activate' && <cmd>`；Windows PowerShell：`& "<venv>\Scripts\Activate.ps1"; if ($?) { <cmd> }` |

约束：

- 三者**同时提供**会直接返回结构化错误 `"local_exec_command env profile 参数互斥……"`，**不**会发到执行端。
- 未提供三者时原样透传（与改动前行为一致）。
- `command` 为空时：若也没有 profile，走老路径；若提供了 profile，直接报错「command 为空，无法套用 env profile」。

---

## 3. 调用链与 OS 识别

### 3.1 调用位置

`server.py::execute_tool` 进入本地执行端路由后、**安全扫描之前**调用：

```
execute_tool
  → 定位 active_device_id / 读取 executor_data
  → _apply_llm_default_timeouts_for_local_tools    # 仅补 timeout_seconds
  → _wrap_local_exec_command_with_env_profile(args, executor_data)    # ← 这里
  → _server_local_exec_invokes_cmd_exe / _scan_sensitive_local_exec_command  # 扫描「包装后」的 command
  → _send_run_tool_and_wait_stream    # payload 已无 conda_env/venv 等字段
```

关键点：

- 先包装，**后扫描**。原因：若反过来，agent 可以用 `conda_env="torch2"` + `command="rm -rf /"` 把敏感命令藏在 profile 参数后面规避云端扫描。先包装后扫描能保证扫描看到的就是真正下发给执行端的那一行。
- double-check 通过后重试路径（`approved_args = dict(parsed_tool_args) + __double_check_approved=True`）会**再跑一次包装**，因为 `parsed_tool_args` 是原始 agent args 仍含 `conda_env`；两次包装语义等价。

### 3.2 OS 识别来源：`device_name` 前缀

`conda run` 本身跨平台，但 `venv` 分支必须在 Unix `source` 与 Windows PowerShell `Activate.ps1` 之间分叉。

Flops 现有的执行端注册信息**没有**单独的 `os` / `platform` 字段；服务端通过 `executor_data["device_name"]` 的默认前缀识别：

| `device_name` 前缀（不区分大小写） | 判定 |
|-----------------------------------|------|
| `Windows-` / `Windows_` / 等于 `Windows` | `windows` |
| `Darwin-` / `Linux-` / `mac-` / `macos-` / `freebsd-` 等 | `unix` |
| 其它（用户手改过 device_name） | **未知** |

未知时**按 Unix 处理**（venv 的 Unix 形态兼容性更好）。这是已知局限：若用户在 Windows 上手改了 `device_name`，`venv` 分支会产出 POSIX 语法，在 pwsh 里执行会失败；此时 agent 应改用 `conda_env`（跨平台），或手动在 `command` 里写 PS 激活。

默认 `device_name` 由 `FlopsDesktop` 侧 `f"{platform.system()}-{hostname}"` 生成，见
`FlopsDesktop/python_core/shared/storage/storage.py`。

---

## 4. 向前兼容的承诺

**服务端改写的是 `command` 本身**，并在 `_send_run_tool_and_wait_stream(arguments=args, ...)` 之前**就地弹出** `conda_env` / `conda_prefix` / `venv` 三个字段。发往执行端 WebSocket 的 `run_tool.arguments` 字典只含既有字段：

- `command`（已是包装后的字符串）
- `cwd`
- `timeout_seconds`
- `executor_id`
- `description`（如有）
- `__double_check_approved`（如经过双检）

因此：

- 任何历史版本的 `FlopsDesktop python_core` 只要能跑 `conda run ...` / 正常 source venv 激活脚本，就能享用此特性，**不需要升级客户端**。
- 执行端未来若想接管这层包装（比如要做更精细的 extra_env / PATH 注入），需要自己声明新 capability，服务端再据此分叉：`有新 cap → 传原字段` / `无新 cap → 像现在这样在云端包装`。当前只有第二条路径。

---

## 5. 行为细节 & 已知坑

### 5.1 `conda run` 约束

- 执行端 login shell 的 PATH 必须能找到 `conda`。`run_via_user_shell` 在 Unix 上用 `zsh -il` / `bash -il`、Windows 上用 `pwsh -Login`，一般会加载用户的 profile，但如果 conda 被 lazy-init（例如仅在 `~/.zshrc` 的某分支才 `conda init`），可能还是找不到。
- `--no-capture-output`：避免 `conda run` 把 stdout/stderr 缓冲到进程结束才一次性吐出，配合现有 PTY 流式展示。
- **shell 元字符的作用域**：`conda run -n X python a.py | tee log` 中的 `|` 由外层 shell 解析；`tee` 并不在 conda 环境里。多数「跑一个 python 脚本」场景无影响，复杂管道场景 agent 需要自己拼 `bash -lc "..."` / `pwsh -Command "..."`。

### 5.2 `venv` 分支

- Unix：`. '<venv>/bin/activate' && <cmd>`。对含空格/引号的路径，`<venv>` 使用 POSIX 单引号转义（`_shell_quote_posix`），避免路径被拆词。
- Windows：`& "<venv>\Scripts\Activate.ps1"; if ($?) { <cmd> }`。PowerShell 不支持 `&&`，用 `if ($?)` 判定上一条成功才继续；这也意味着 `<cmd>` 本身**不能**再依赖 `&&` 跨命令串联（在 PS 里本来就不支持）。
- OS 未识别时按 Unix 处理（见 §3.2）。

### 5.3 与安全审查的交互

- 用户在「敏感命令双检确认弹窗」里看到的是**包装后**的 command（`result["command"] = _cmd_line`），对执行端实际会跑的命令是透明的。
- 若 agent 同时传入互斥字段，返回 `{"success": false, "error": "…参数互斥…", "tool_name": "local_exec_command"}`，**不会**触发扫描或下发执行端。

### 5.4 未实现

以下内容**当前版本不支持**，如需扩展请扩表：

- `extra_env`（声明式注入环境变量）：需要在 POSIX / PowerShell 两套语法间统一策略。
- 基于 capability 的执行端侧包装：目前不发 capability。
- 自动探测执行端 OS 的权威渠道（比 `device_name` 前缀更可靠）：需要执行端上报新字段。

---

## 6. 源码参考

| 位置 | 作用 |
|------|------|
| `server.py::LOCAL_EXECUTOR_TOOLS`（`local_exec_command` 定义） | 工具 schema；声明 `conda_env` / `conda_prefix` / `venv` 参数 |
| `server.py::_detect_executor_os_kind` | 基于 `executor_data.device_name` 前缀的 OS 粗识别 |
| `server.py::_shell_quote_posix` | POSIX 单引号转义（用于 venv Unix 分支的路径） |
| `server.py::_wrap_local_exec_command_with_env_profile` | 真正做包装 + 字段剥离；返回 `(new_args, err)` |
| `server.py::_LOCAL_EXEC_ENV_PROFILE_KEYS` | `("conda_env", "conda_prefix", "venv")`，便于未来扩展字段族时集中管理 |
| `server.py::execute_tool`（local 工具 else 分支） | 在敏感扫描**之前**调用包装函数 |
| `FlopsDesktop/python_core/shared/service/runtime_service.py::exec_workspace_command` | 执行端侧，收到已包装好的 `command` 按既有逻辑跑，不感知新字段 |
| `FlopsDesktop/python_core/executor/shell_runner.py::run_via_user_shell` | Unix PTY + `zsh/bash -il`、Windows `pwsh -Login -File` 的实际承载 shell |

---

## 7. 使用建议（写给 agent prompt / 技能作者）

- **优先 `conda_env`**：跨平台、与执行端 OS 无关。
- 仅在「创建 conda 环境」这一步本身（`conda create -n torch2 ...`）**不**传 `conda_env`；其后的 `pip install`、`python ...`、`pytest` 等**都**带上。
- 不要同时写 `conda_env=...` 和 `conda activate ...` —— 会把环境嵌套两层且容易失败。
- 复杂 shell 管道 / 重定向：若必须在环境内跑整条 pipeline，显式写 `conda_env="X"` + `command="bash -lc 'A | B > c.log'"`。

相关技能模板示例见 `native_skills/paper-digest/SKILL.md` 第三步。

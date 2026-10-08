# `local_exec_command` Env Profile（conda / venv 环境激活）

`local_exec_command` 工具支持可选 **env profile** 参数：`conda_env` / `conda_prefix` / `venv`。
Agent 传入其一，系统会自动把 `command` 包装进对应的环境激活语法，不必在 `command` 里手写 `conda activate xxx && ...`。

**新版执行端**（声明 capability `executor.command.env_profile`）**原生**处理这三个字段；
**旧版执行端**不具备该 capability 时，由**云端服务端就地包装**并剥离字段，保持与历史 payload 完全兼容。
两条路径对 agent 是**透明等价**的。

此外还有一个独立的 capability `executor.command.conda`，由执行端**每次**上报能力时重新探测
`shutil.which("conda")` 与一组常见安装路径（`~/miniconda3/bin/conda` 等）后决定是否声明（**无进程内缓存**）。
**只有在线执行端里至少一台具备该 cap 时**，Flops 服务端才会把 `conda_env` / `conda_prefix` 两个参数暴露给 LLM 的 `local_exec_command` 工具 schema；
否则 agent 视角根本看不见这两个字段，避免「本机没 conda 却告诉 agent 可以 `conda_env="torch2"`」的错乱。
`venv` 始终保留（不依赖 conda）。用户新装或卸载 conda 后，下一轮能力同步即可反映，无需重启 Core。

> 本文描述「设计事实」。若实现与本文不符，以 `server.py` / `FlopsDesktop/python_core/shared/service/runtime_service.py` 为准，并请同步更新本文。

---

## 1. 设计目标

1. 让聊天 agent 不用在 `command` 里手写 `conda activate xxx && ...` / `source .../activate && ...`；
   直接通过结构化字段声明想要的运行环境，引号/转义/OS 分支由系统统一处理。
2. **向前兼容**：
   - 旧版 `FlopsDesktop` 执行端不感知新字段 → 服务端剥离并代为包装。
   - 新版执行端 → 声明 capability，服务端透传字段，执行端按 `sys.platform` 自行包装（更权威，venv Unix/Windows 分支更可靠）。
3. **不绕过安全审查**：所有路径在进入敏感扫描前都做统一的输入校验，不允许把可被 shell 解释的元字符塞进 profile 字段里。

---

## 2. 工具参数（schema 层）

`server.py::LOCAL_EXECUTOR_TOOLS[0]`（`local_exec_command`）新增三个**互斥**可选字段：

| 字段 | 含义 | 包装后 command 形态 | 需要的执行端能力 |
|------|------|----------------------|-----------------|
| `conda_env` | conda 环境名（如 `torch2`） | 非 Windows：`conda run -n "<env>" --no-capture-output bash -c '…'`，其中 `bash -c` 内在执行 `<cmd>` 前注入 `LD_LIBRARY_PATH`（`$CONDA_PREFIX/lib` 及 `site-packages/torch/lib` 等，与 `conda activate` 后常见效果对齐）；Windows：仍为单层 `conda run -n ... --no-capture-output <cmd>` | `executor.command.conda` |
| `conda_prefix` | conda 环境目录的绝对路径 | 同上，`-p "<prefix>"` 模式 | `executor.command.conda` |
| `venv` | Python venv 目录路径 | Unix：`. '<venv>/bin/activate' && <cmd>`；Windows PowerShell：`& "<venv>\Scripts\Activate.ps1"; if ($?) { <cmd> }` | —（不依赖额外能力） |

**动态 schema**：`build_available_tools_for_chat` 会根据当前在线执行端的能力并集（`union_caps`）**裁剪**发给 LLM 的工具 schema。
具体见 `_project_local_exec_command_tool_for_caps`：`executor.command.conda` 不在 cap 集合里就把 `conda_env` / `conda_prefix`
从 `properties` 中剔除，并改写 description 不再提「可以用 conda」。agent 视角只剩 `venv`（以及无环境隔离模式）。

### 2.1 输入校验（服务端 + 执行端，各做一遍）

在包装或透传**之前**统一校验，两条路径规则一致（纵深防御）：

- 三字段**同时提供**：结构化报错 `"local_exec_command env profile 参数互斥……"`，不下发执行端。
- `conda_env` 值必须匹配 `^[A-Za-z0-9._-]+$`（conda 官方名字字符集之内；禁止 `;` / 空格 / `` ` `` 等注入字符）。
- `conda_prefix` / `venv` 路径禁止包含：反引号 `` ` ``、`$`、双引号 `"`、换行、NUL。
  原因：这些字符在 `conda run -p "<prefix>"` / PowerShell `"<venv>\Scripts\..."` 的双引号包裹中可能被 shell 解释或跳出字面量。
- 未提供三者时原样透传（与改动前行为一致）。
- `command` 为空 + 有 profile：直接报错「command 为空，无法套用 env profile」。

服务端函数：`_validate_local_exec_env_profile_args`
执行端函数：`_validate_local_exec_env_profile`（`FlopsDesktop/.../runtime_service.py`）

---

## 3. 调用链与 OS 识别

### 3.1 `execute_tool` 内分叉

```
execute_tool（Flops/server.py）
  → 读取 executor_data / executor_caps
  → _apply_llm_default_timeouts_for_local_tools              # 仅补 timeout_seconds
  → _validate_local_exec_env_profile_args                    # ★ 统一输入校验
  → if "executor.command.conda" not in executor_caps:
        # Redis 里尚未含该 cap（本机未探测到 conda 或能力尚未同步）→ 静默丢弃 conda_env / conda_prefix
        args.pop("conda_env"); args.pop("conda_prefix")
  → if "executor.command.env_profile" in executor_caps:
        # 新版执行端：透传剩余字段，等执行端自己包装
        pass
     else:
        # 旧版执行端：服务端包装 + 剥离三字段（保持旧 payload）
        _wrap_local_exec_command_with_env_profile(args, executor_data)
  → _server_local_exec_invokes_cmd_exe
  → _scan_sensitive_local_exec_command
  → _send_run_tool_and_wait_stream
        ├─ 旧版执行端：payload.command 已是包装后的字符串，继续走老代码
        └─ 新版执行端：payload 含 env 字段 → exec_workspace_command 先校验再调用 _apply_local_exec_env_profile_wrap
              （若 conda_env/conda_prefix 命中但本机找不到 conda，则再兜一次底：退回原命令，不抛错）
```

关键点：

- **先校验、再决定分叉路径**；两条路径看到的字段语义一致。
- 旧版路径包装**后**扫描（扫到的即是发给执行端真正会跑的那一行）；新版路径扫描作用在原始 `command`，但因为字段已严格校验，无法把危险命令藏进 profile 字段。
- double-check 通过后重试路径（`approved_args = dict(parsed_tool_args) + __double_check_approved=True`）会**再跑一次**该分叉流程，幂等。
- `__double_check_approved` **只由服务端在用户批准后注入**：`flops_runner._stage_tool_slot` 会把模型自带的所有 `__` 前缀键在入口剥掉（`_strip_model_internal_args`），`/api/tools/test[.stream]` 直连通道同样剥。模型能自带就等于自批准，扫描与确认会一起失效。

### 3.2 OS 识别来源

| 路径 | OS 依据 | 可靠性 |
|------|---------|--------|
| 旧版服务端包装 | `executor_data["device_name"]` 前缀（`Windows-` / `Darwin-` / `Linux-` …） | 粗略；用户改 device_name 后会落入 Unix 分支 |
| 新版执行端包装 | `sys.platform` 直接判定 | 权威 |

默认 `device_name` 由 `FlopsDesktop` 侧 `f"{platform.system()}-{hostname}"` 生成，见
`FlopsDesktop/python_core/shared/storage/storage.py`。

**结论**：鼓励用户升级到声明了 `executor.command.env_profile` 的新版执行端（0.1.14+；env profile 与 conda 能力自该版本起）；
即便不升级，大部分 conda 场景跨平台一致，仍然可用，仅 `venv` 分支在「Windows + 手改 device_name」的罕见组合下需要手动写 PS 激活。

---

## 4. 向前/向后兼容的承诺

### 4.1 旧版执行端 → 新版服务端

- 服务端检测 `executor.command.env_profile` 不在 `executor_caps` → 就地包装并**弹出** `conda_env` / `conda_prefix` / `venv`。
- 发往执行端 WebSocket 的 `run_tool.arguments` 字典只含既有字段（`command` / `cwd` / `timeout_seconds` / `executor_id` / `description` / `__double_check_approved`）。其中 `__double_check_approved` 一律是服务端批准后注入的（见 §3.1 末条），不会来自模型参数或直连 API 的调用方。
- 执行端代码完全无感，按既有逻辑跑。

### 4.2 新版执行端 → 旧版服务端

- 旧版 `server.py` 不认识这三个字段，直接不下发 → 新版执行端收到的 payload 里没有 `conda_env` 等字段，跳过包装分支，和旧版一样只跑 `command` 原文。
- 用户如果想在旧服务端里用 env profile，只有服务端升级后才会生效。但这**不会报错**，只是字段被静默丢弃。

### 4.3 新版执行端 → 新版服务端

- 服务端检测 capability → 透传三字段 → 执行端 `exec_workspace_command` 调用 `_validate_local_exec_env_profile` 再做一次校验，然后 `_apply_local_exec_env_profile_wrap` 按 `sys.platform` 包装。
- 校验规则两端完全一致，无状态差异。

---

## 5. 行为细节 & 已知坑

### 5.1 `conda run` 约束

- 执行端 login shell 的 PATH 必须能找到 `conda`。`run_via_user_shell` 在 Unix 上用 `zsh -il` / `bash -il`、Windows 上用 `pwsh -Login`，一般会加载用户的 profile，但如果 conda 被 lazy-init（例如仅在 `~/.zshrc` 的某分支才 `conda init`），可能找不到。
- `--no-capture-output`：避免 `conda run` 把 stdout/stderr 缓冲到进程结束才一次性吐出，配合现有 PTY 流式展示。
- **shell 元字符作用域**：`conda run -n X python a.py | tee log` 中的 `|` 由外层 shell 解析；`tee` 并不在 conda 环境里。多数「跑一个 python 脚本」场景无影响，复杂管道场景 agent 需要自己拼 `bash -lc "..."` / `pwsh -Command "..."`。

### 5.2 `venv` 分支

- Unix：`. '<venv>/bin/activate' && <cmd>`。对含空格/引号的路径，`<venv>` 使用 POSIX 单引号转义，避免路径被拆词。
- Windows：`& "<venv>\Scripts\Activate.ps1"; if ($?) { <cmd> }`。PowerShell 不支持 `&&`，用 `if ($?)` 判定上一条成功才继续；这意味着 `<cmd>` 本身**不能**再依赖 `&&` 串联（PS 本来就不支持）。
- 新版执行端：按 `sys.platform == "win32"` 选分支；旧版服务端 fallback：按 `device_name` 前缀，未识别时按 Unix 处理。

### 5.3 与安全审查的交互

- 旧版 fallback 路径：用户在「敏感命令双检确认弹窗」里看到的是**包装后**的 command，对执行端实际会跑的命令透明。
- 新版透传路径：弹窗显示的是原始 `command`（不含 profile 包装前缀）。由于 profile 字段被严格校验，无法成为绕过审查的通道。

### 5.4 未实现

- `extra_env`（声明式注入环境变量）：需要在 POSIX / PowerShell 两套语法间统一策略。
- Agent/UI 层展示「当前命令将以 env `X` 运行」的结构化标签：当前仅体现在 command 字符串里。

---

## 6. 源码参考

| 位置 | 作用 |
|------|------|
| `server.py::LOCAL_EXECUTOR_TOOLS`（`local_exec_command` 定义） | 工具 schema；声明 `conda_env` / `conda_prefix` / `venv` 参数 |
| `server.py::_LOCAL_EXEC_ENV_PROFILE_CAPABILITY` | capability 常量 `executor.command.env_profile` |
| `server.py::_LOCAL_EXEC_CONDA_CAPABILITY` | capability 常量 `executor.command.conda` |
| `server.py::_project_local_exec_command_tool_for_caps` | 动态裁剪 local_exec_command schema（无 conda cap → 摘 conda_env/conda_prefix） |
| `FlopsDesktop/.../runtime_service.py::_detect_conda_available` | 本机 conda 探测（每次调用重新跑，无进程缓存）；决定是否声明 `executor.command.conda` |
| `server.py::_validate_local_exec_env_profile_args` | 统一输入校验（两条路径都先过） |
| `server.py::_executor_supports_env_profile` | 根据 `executor_caps` 判断走透传还是包装 |
| `server.py::_wrap_local_exec_command_with_env_profile` | 【旧版 fallback】就地包装 + 字段剥离 |
| `server.py::_detect_executor_os_kind` | 基于 `device_name` 前缀的 OS 粗识别（仅 fallback 用） |
| `server.py::_shell_quote_posix` | POSIX 单引号转义（用于 venv Unix 分支的路径） |
| `server.py::execute_tool`（local 工具 else 分支） | 在敏感扫描**之前**完成校验 + 分叉 |
| `FlopsDesktop/.../runtime_service.py::_validate_local_exec_env_profile` | 【新版执行端】同规则输入校验 |
| `FlopsDesktop/.../runtime_service.py::_apply_local_exec_env_profile_wrap` | 【新版执行端】按 `sys.platform` 包装 |
| `FlopsDesktop/.../runtime_service.py::exec_workspace_command` | 在现有 cmd.exe / 敏感扫描之前调用校验 + 包装 |
| `FlopsDesktop/.../runtime_service.py::_get_executor_capabilities_list` / `runtime_info` | 声明 `executor.command.env_profile` |
| `FlopsDesktop/python_core/executor/shell_runner.py::run_via_user_shell` | Unix PTY + `zsh/bash -il`、Windows `pwsh -Login -File` 的实际承载 shell |

---

## 7. 使用建议（写给 agent prompt / 技能作者）

- **优先 `conda_env`**：跨平台、与执行端 OS 无关。
- 仅在「创建 conda 环境」这一步本身（`conda create -n torch2 ...`）**不**传 `conda_env`；其后的 `pip install`、`python ...`、`pytest` 等**都**带上。
- 不要同时写 `conda_env=...` 和 `conda activate ...` —— 会把环境嵌套两层且容易失败。
- 不要在 profile 字段里写 shell 元字符（服务端与执行端都会拦）。
- 复杂 shell 管道 / 重定向：若必须在环境内跑整条 pipeline，显式写 `conda_env="X"` + `command="bash -lc 'A | B > c.log'"`。

相关技能模板示例见 `native_skills/paper-digest/SKILL.md` 第三步。

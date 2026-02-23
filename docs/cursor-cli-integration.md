# Cursor CLI 能力梳理与接入本地执行器方案

## 一、Cursor CLI 能力梳理

### 1.1 定位与入口

- **定位**：在终端中运行 Cursor 的 AI Agent，不依赖 Cursor IDE 图形界面。
- **安装**：`curl https://cursor.com/install -fsSL | bash`（官方示例）。
- **典型用法**：`cursor agent chat "find one bug and fix it"`。
- **状态**：Beta，一般需 Cursor 订阅；可读改删文件、执行 shell，仅建议在可信环境使用。

### 1.2 核心能力（与 Flops 相关）

| 能力 | 说明 |
|------|------|
| 生成/修改/删除文件 | Agent 可写代码、改项目文件。 |
| 执行 shell 命令 | 通过 Shell Mode 等，带安全校验与输出。 |
| 搜索代码库 | 语义/代码搜索，理解项目后执行任务。 |
| 多模型 | 可选 Anthropic、OpenAI、Gemini、Cursor 等。 |
| Headless / 脚本化 | 用于 CI、自动化；需配置 API Key 与权限。 |

### 1.3 Headless 与脚本化

- **Headless 模式**：供脚本与 CI/CD 使用，无交互 UI。
- **常见要求**（来自社区/示例）：
  - 配置 **Cursor API Key**（如 `CURSOR_API_KEY`）。
  - 工作区权限等可放在 `~/.cursor/cli-config.json`。
  - MCP 等若需交互授权，在 headless 下可能需预先配置。
- **已知问题**（社区反馈）：
  - 部分场景下进程不返回、需手动中断。
  - 部分命令仍会拉起交互界面；headless 行为仍在演进。
  - 建议作为「可选增强能力」，失败时回退到现有 `local_exec_command` 等。

### 1.4 与 Flops 的对应关系

- Flops 已有：`local_exec_command`（白名单 shell）、`local_list_files`、`local_read_file`、`local_detect_run_summary`。
- Cursor CLI 提供的是「在本地工作区跑一段 AI 任务」（如「修个 bug」「按说明改代码」），属于**任务级**能力，而不是单条命令或单文件读写。
- 接入方式：在本地执行器上增加**一种新能力**，对应**一个新本地工具**，由云端 Agent 在需要时调用「在指定执行端上跑 Cursor Agent」。

---

## 二、接入目标与原则

- **目标**：把 Cursor CLI 作为本地执行器的一种可选能力，云端可在「有该能力的执行端」上发起「在指定工作目录执行一段 Cursor Agent 任务」。
- **原则**：
  - 能力可选：仅当执行端检测到 Cursor CLI 可用（且可选地已配置 API Key）时才上报能力、暴露工具。
  - 与现有工具并列：不替代 `local_exec_command`，而是多一个 `local_cursor_agent`（或类似命名）。
  - 失败可降级：超时/未安装/headless 异常时返回明确错误，Agent 可改用 `local_exec_command` 等。

---

## 三、设计要点

### 3.1 能力与工具

- **新能力标识**：`executor.cursor.agent`（与现有 `executor.command.exec`、`executor.files.list` 等并列）。
- **新本地工具**（建议名）：`local_cursor_agent`。
  - **参数建议**：
    - `prompt`（必填）：发给 Cursor Agent 的自然语言任务描述。
    - `executor_id`（可选）：目标执行端，不填则用当前会话默认。
    - `cwd`（可选）：工作目录（相对工作区根或绝对路径），Cursor 在该目录下执行。
    - `timeout_seconds`（可选）：超时秒数，默认 300（Cursor 任务可能较长）。
  - **返回**：与现有本地工具一致，如 `{ "ok": true, "stdout": "...", "stderr": "...", "exit_code": 0 }` 或失败时的 `error`。

### 3.2 执行端（Runtime）行为

- **能力上报**：
  - 在 `_touch_executor_presence`（注册/心跳）中，若检测到本机可调用 Cursor CLI（见下），则在 `capabilities` 中增加 `executor.cursor.agent`。
  - 检测方式：`shutil.which("cursor")` 或等价方式；可选：检测 `CURSOR_API_KEY` 或 `~/.cursor/cli-config.json` 存在，再上报能力（避免暴露「可用但未配置」的项）。
- **执行逻辑**（新方法，如 `run_cursor_agent(payload)`）：
  - 解析 `prompt`、`cwd`、`timeout_seconds`；`cwd` 用现有 `_resolve_workspace_path` 解析。
  - 构造命令行：`cursor agent chat "<escaped_prompt>"`；若官方支持 `--headless`、`--yes` 等，一并传入以减少交互。
  - 在解析后的 `cwd` 下起子进程，设置 `timeout_seconds`，捕获 stdout/stderr。
  - 若进程被取消（如 `_cancel_all_event`），终止子进程并返回取消结果。
  - 返回统一结构：`ok`、`stdout`、`stderr`、`exit_code` 或 `error`。

### 3.3 服务端行为

- **工具定义**：在 `LOCAL_EXECUTOR_TOOLS` 中增加 `local_cursor_agent` 的 schema（与上一致）。
- **能力映射**：在 `LOCAL_TOOL_CAPABILITY_REQUIREMENTS` 中增加 `"local_cursor_agent": ["executor.cursor.agent"]`。
- **路由与执行**：沿用现有 `local_*` 分支：按 `executor_id`/默认/记忆选执行端，校验在线与 `capabilities` 含 `executor.cursor.agent`，写任务、轮询结果；无需改 execute_tool 主流程，仅多一个工具名分支在本地执行端侧实现。

### 3.4 安全与策略

- **权限**：Cursor CLI 本身具备文件与 shell 能力，仅在用户已信任的 Flops 执行端上启用；不扩大信任边界。
- **超时**：必须设置上限（如 300s），避免长时间占用。
- **敏感任务**：若后续需要，可对 `prompt` 做关键词/策略检查，或要求高危任务二次确认（与现有 `local_exec_command` 敏感规则类似）。

---

## 四、实现步骤建议

### 4.1 执行端（FlopsDesktop/python_core/runtime.py）

1. **检测 Cursor CLI**  
   - 新增 `_cursor_cli_available()`：`shutil.which("cursor")`，可选加 `CURSOR_API_KEY` 或配置文件存在判断。  
   - 在 `_touch_executor_presence` 里，若为 True，则把 `"executor.cursor.agent"` 加入 `capabilities`。

2. **实现 `run_cursor_agent(payload)`**  
   - 参数：`prompt`、`cwd`、`timeout_seconds`。  
   - 转义 `prompt`（避免破坏命令行），解析 `cwd`（`_resolve_workspace_path`），设置超时与取消。  
   - 子进程：`cursor agent chat "..."`，必要时加 `--headless`（以官方文档为准）。  
   - 返回：`{ "ok": True/False, "stdout": "...", "stderr": "...", "exit_code": n }` 或带 `error`。

3. **接入任务分发**  
   - 在 `_run_local_tool_task` 中增加：`if tool_name == "local_cursor_agent": return self.run_cursor_agent(arguments)`。

### 4.2 服务端（server.py）

1. **LOCAL_EXECUTOR_TOOLS**  
   - 追加 `local_cursor_agent` 的 function 定义（name、description、parameters：prompt、executor_id、cwd、timeout_seconds）。

2. **LOCAL_TOOL_CAPABILITY_REQUIREMENTS**  
   - 增加 `"local_cursor_agent": ["executor.cursor.agent"]`。

3. **execute_tool**  
   - 无需改逻辑；已有 `local_*` 分支会按 tool_name 下发任务，执行端实现 `local_cursor_agent` 即可。

### 4.3 文档与配置（可选）

- 在 Flops 用户文档中说明：若需「在本地用 Cursor Agent 执行任务」，需安装 Cursor CLI 并（在 headless 下）配置 API Key；仅当执行端上报 `executor.cursor.agent` 时该工具可用。
- 若后续支持「仅当配置了 Cursor 才显示该工具」，可在执行端根据配置决定是否上报能力。

---

## 五、与现有能力的关系

- **local_exec_command**：单条 shell 命令、白名单、敏感规则、可二次确认；适合明确、可控的脚本/命令。
- **local_cursor_agent**：一段自然语言任务，由 Cursor Agent 在本地自主规划（可能多步读写、执行）；适合「修 bug」「按说明改代码」等任务级需求。
- 二者互补：简单操作用 `local_exec_command`；需要「理解代码再改」时用 `local_cursor_agent`。云端 Agent 根据用户意图与工具描述选择。

---

## 六、风险与后续优化

- **Cursor CLI 行为变化**：Headless 与参数可能随版本变化，需以官方文档为准并做兼容。
- **超时与挂起**：Headless 已知存在不返回的情况，建议超时后强制终止并返回超时错误，由云端 Agent 提示用户或降级。
- **后续可做**：从配置文件读取 `cursor` 路径、支持传入 `--model`、或对 `prompt` 做简单策略/敏感词过滤。

---

## 七、Cursor CLI 的两种交互方式（官方）

### 7.1 交互式命令行（默认）

- **行为**：`cursor agent chat "第一个问题"` 启动后，会先回答这条问题（终端里会有动态出现/消失的行、流式输出），**回答完后进程不退出**，可以继续在命令行里输入 follow-up 问题，形成多轮对话。
- **退出**：需**连续按两次 Control+C** 才会结束进程（第一次有时仅中断当前输入，第二次才退出）。
- **适用**：人在终端前直接使用、多轮追问。
- **与 Flops 的关系**：若我们用「默认无参数」方式调用，子进程会一直不退出，导致本地 executor 一直等、云端轮询超时或用户取消。因此 Flops 必须用下面的「非交互」模式。

### 7.2 非交互 / 脚本化（Headless、Print 模式）

- **入口**：使用 **`-p` / `--print`**，即「print mode」：只执行**一条** prompt，把回答输出到 stdout，**完成后进程直接退出**，无 follow-up。
- **官方说明**：用于脚本与自动化（[Headless CLI](https://cursor.com/docs/cli/headless)、[Parameters](https://cursor.com/docs/cli/reference/parameters)）。
- **输出格式**（`--output-format`）：
  - **`text`**（默认）：只输出最终文本，适合简单脚本。
  - **`json`**：结构化结果，适合程序解析。
  - **`stream-json`**：**每行一个 JSON 对象**（NDJSON），便于程序逐行解析、不必等整段输出结束。每行包含：
    - **`type`**：事件类型，如 `system`（初始化）、`assistant`（助手输出）、`tool_call`（读文件/写文件等）、`result`（结束，含 `duration_ms` 等）。
    - **`subtype`**：如 `tool_call` 的 `started` / `completed`。
    - **`message.content[0].text`**：当 `type == "assistant"` 时，为**增量文本 delta**（配合 `--stream-partial-output` 会逐段输出，否则可能整段一次）。
    - 见到 **`type == "result"`** 即表示 Cursor 已答完并退出。
  - 配合 **`--stream-partial-output`** 时，`assistant` 事件会**多次出现、每次带一小段 text**，适合实时展示或往后端/前端流式推送。
  - **为何更好**：程序能区分「助手在输出」「在调工具」「已结束」；可只提取助手正文返回给用户；后续做「流式推到聊天界面」时可直接转发这些 JSON 行。
- **修改文件**：在 print 模式下若希望 Agent 直接改文件，需加 **`--force`**（或 `--yolo`）；否则只给出建议不写入。
- **Headless 信任**：无图形界面时可加 **`--trust`**，信任工作区以免交互式确认卡住。**Flops 的 `local_cursor_agent` 已固定传入 `--trust`**，避免「Workspace Trust Required」导致任务失败或 Agent 绕道用 `local_exec_command`。

**结论**：Flops 的 `local_cursor_agent` 应使用 **`-p`（--print）**，必要时加 **`--output-format stream-json --stream-partial-output`**，这样既能让进程在「答完即退」、不依赖两次 Ctrl+C，又为后续「流式推到前端」预留了解析流式 JSON 的能力。

### 7.3 本地查看 Cursor 的两种用法

```bash
# 交互式：回答后可继续提问，需两次 Ctrl+C 退出
cd /Users/steven/Projects/FlowSeries/Flops
cursor agent chat --model auto "用 3 句话概括这个项目是做什么的，不要改任何文件。"

# 非交互（脚本）：答完即退出，适合 Flops / 自动化
cursor agent chat --model auto -p "用 3 句话概括这个项目是做什么的，不要改任何文件."
```

### 7.4 三层（Executor / 云端 Agent / 用户界面）如何呈现

| 层级 | 职责 | 当前实现 | 后续可做（流式） |
|------|------|----------|------------------|
| **本地 Executor** | 起 Cursor 子进程、收 stdout/stderr、支持取消 | 用 `-p` 一次执行，等进程退出后把整段 stdout 作为 result 返回 | 用 `stream-json` + `stream-partial-output` 按行解析，把 `assistant` 的 text delta 通过 task_stream API 推给云端 |
| **云端 Agent** | 发工具调用、等结果或收流、把内容给用户 | 轮询 local task 结果，收到一次「completed + 整段 result」后交给模型并回复用户 | 在 chat SSE 里增加 `tool_stream` 事件，把 Executor 推上来的 Cursor 输出 chunk 转发给前端 |
| **用户聊天界面** | 展示 Cursor 执行状态与输出 | 工具调用期间显示「running」，完成后展示整段 Cursor 输出 | 工具调用中实时展示 Cursor 的流式输出（终端风格或 Markdown 流式），结束再标 completed |

当前：Executor 用 `-p` 保证「答完即退」并返回整段结果；云端与前端仍是「等工具完成再展示」。后续：Executor 解析 stream-json、按 task_id 推送 chunk → 云端 SSE 转发 → 前端流式展示，体验接近「在聊天里看 Cursor 边想边输出」。

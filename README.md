# Flow-Oriented Pilot Service (Flops)

## Intro

Flops 是一个**会动手的对话助手**：用自然语言聊天，它会按需调用真实能力（查任务、查天气、农历等）并把结果组织成回答。

**核心架构**：一个云端 Bot，所有电脑端（桌面/本机）作为**执行器**，任意端（Web、手机、桌面、微信）都可作为**聊天界面**。你在哪端说话，就在哪端看回复；需要在本机执行的操作由对应电脑端执行器完成。

**与 FlowTask 结合**：提供主动的任务管理与执行能力——通过对话查任务、看进度、分析任务树，并由执行器配合完成需要本机执行的任务。

---

## How to run

### Server


- **正式环境**：已部署在 `https://flops.xenotech.studio/api/...`，各端可配置该基地址连接。
```bash
pip install fastapi uvicorn redis litellm httpx cryptography
# 若需在 Flops 内嵌 FlowDoc 编辑器并经 Flops 代理文档同步/快照/WS，再装：pip install websockets
uvicorn server:app --host 0.0.0.0 --port 8300 --reload
```

- **API Key**：`cp config_sample.py config.py`，在 `config.py` 里填 OpenRouter API Key；或环境变量 `LITELLM_OPENROUTER_API_KEY`。
- **Redis**：`localhost:6379`。db=7 用户与对话，db=21 业务数据。`config.py` 已加入 `.gitignore`。

### 提交前检查

仓库装了几道跟代码质量、格式相关的自动检查，提交时（以及 push/PR 时的 CI）会跑。

提交标题遵循 Conventional Commits（类型限定白名单，细节由钩子与 CI 校验，违规时会有带示例的提示）。

**首次 clone 后启用（每个 clone 各装一次，不会自动跟着 clone/pull 传播）：**

```bash
npm install                                     # 部分检查依赖的工具，只需一次
git config core.hooksPath scripts/git-hooks     # 让这份 clone 使用仓库里的钩子脚本
```

> **注意**：第二条命令会把本 clone 的钩子入口**整体指向仓库目录**。如果你在这台机器上已配置了**个人钩子层**（timechecker、私有 pre-commit 等，入口在其他目录），请勿执行它——那会把个人层顶掉；跳过本行即可，仓库钩子会由你的个人层按同名事件自动链式调用。

子模块（FlopsDesktop / FlopsMobile / FlopsResourceNode 等）各自是独立的 git 仓库，上面这条本地设置不会跨仓库传播，需要再装一份全局钩子覆盖子模块和这台机器上其他仓库：

```bash
mkdir -p ~/.git-hooks-global
cp scripts/git-hooks/commit-msg ~/.git-hooks-global/commit-msg
chmod +x ~/.git-hooks-global/commit-msg
git config --global core.hooksPath ~/.git-hooks-global
```

（后三条只要在这台机器上装过一次即可——除非某个仓库自己又设了本地 `core.hooksPath` 覆盖掉全局配置。）

**叠加自己的私有钩子**：`core.hooksPath` 只能指向一个目录。若想在仓库钩子之外再挂个人钩子（不进仓库、不影响他人），把它指到自己的目录，目录里放同名薄转发脚本链回仓库钩子：

```bash
mkdir -p ~/my-git-hooks
cat > ~/my-git-hooks/pre-commit <<'EOF'
#!/bin/sh
# 这里先跑自己的私有检查，然后转发回仓库钩子
exec "$(git rev-parse --show-toplevel)/scripts/git-hooks/$(basename "$0")" "$@"
EOF
chmod +x ~/my-git-hooks/pre-commit
git config core.hooksPath ~/my-git-hooks
```

`commit-msg`、`pre-push` 各再放一份同样内容的脚本（按自身文件名转发，内容不用改）。

紧急情况可以 `git commit --no-verify` 跳过本地钩子，不推荐。

### 客户端

#### WebApp

```bash
cd FlopsWeb && npm install && npm run dev
```

前端默认 `http://localhost:5173`，通过代理访问后端。路由：`/` 新对话，`/c/:conversationId` 某对话，`/login` 登录；支持流式 SSE、对话列表与删除。

#### 其他端

- **移动端**：见 [FlopsMobile](./FlopsMobile/README.md) 目录。**Android 打正式包（Release）前需配置 keystore**，详见该目录 README。
- **桌面端**：见 FlopsDesktop 目录

### 微信助手

与各端（Web/手机/桌面）的聊天界面并列的**对话入口**：单例、直连 Server，不代表任何具体用户。任何用户都可加该微信账号为好友，通过微信与 Flops 对话；消息按发信人对应到已注册用户。运行方式见 [backend/subsystems/wechat_terminal_system/README.md](./backend/subsystems/wechat_terminal_system/README.md)。

---

## How the system works

> **想知道一次对话请求在服务端到底经过了什么**：读 [docs/CHAT-REQUEST-WALKTHROUGH.md](docs/CHAT-REQUEST-WALKTHROUGH.md)。
> 它按十站把一条 `chat_v2` 请求从 HTTP 入口跟到把结果读回来，每一步都链到对应代码行；引用受 CI 校验，代码改了行号会跟着走，
> 不会读到过期的说明。下面这一节只是概览。

### 整体架构

```
[ 用户 ]  ←→  [ Web / Mobile / Desktop / 微信 ]  ←→  [ Flops 后端 ]
     ↑                    ↑                              │
  聊天界面              聊天界面              ┌───────────┼───────────┐
                                             ▼           ▼           ▼
  [ 电脑端 ]  ←──────  [ 用户/会话 ]    [ 大模型 ]   [ 工具执行 ]
  执行器                (Redis db7)   (多供应商)  (FlowTask/天气/农历/…)
```

- **后端**：FastAPI，负责认证、对话与消息存储、调用大模型、按模型决策执行工具，通过 SSE 流式返回回复。
- **存储**：Redis。db=7 用户与对话，db=21 业务数据（如云盘）。
- **模型**：LiteLLM 多供应商接入（OpenRouter 为主，MiniMax / Qwen 直连 / DeepSeek / 智谱 等），支持流式输出与 function calling（工具调用）。
- **执行器**：电脑端（如 FlopsDesktop）可兼作执行器，完成需在本机执行的操作；云端只做调度与对话。

### Agent 循环

1. 用户发一条消息 → 后端拼好「系统提示 + 历史消息 + 当前消息」，以及当前会话**已开启的工具列表**。
2. 调用大模型（stream=True）。模型有两种可能：
   - **直接回复文字** → 流式推给前端，本轮结束；
   - **返回 tool_calls** → 后端按顺序执行每个工具，把结果以「工具返回」身份追加进对话，再调一次模型；如此循环，直到模型不再调工具、只输出最终回答（默认不限步数）。
3. 即：多轮「模型 → 可能调工具 → 把结果喂回模型」直到得到最终回复。

循环本体在框架 `backend/flops_agent`（`Runner.drive` / `loop` / `run_step`），Flops 只覆写钩子；每一步在生产代码里
落在哪见 [docs/CHAT-REQUEST-WALKTHROUGH.md](docs/CHAT-REQUEST-WALKTHROUGH.md) 第四站起，框架设计见
[backend/flops_agent/docs/README.md](backend/flops_agent/docs/README.md)。

### 工具系统

- **按路径组织的工具包**：`/tools` 导航与包管理；`/tools/planning` **Planning 工具包**（计划、规划、定时任务、执行与进度追踪等；任务列表与树等）；`/tools/general` 时间、天气、农历；`/tools/astro` 月相等；`/tools/web_search` Web search（网页搜索 + fetch_url_rendered 渲染读页 + fetch_url 裸 HTTP）；`/tools/web_reading` 有目标阅读。
- **会话级「打开哪些包」**：通过导航工具在对话中打开/关闭工具包；模型只在当前已打开的包里选工具调用，避免无关工具干扰。
- **定义与执行**：每个工具有名称、描述、参数（给模型用）和对应 handler；后端根据模型返回的 tool_call 调用 handler，把返回值写回对话。

### 各端职责

| 端 | 技术 | 职责 |
|----|------|------|
| FlopsWeb | Vite + React | 登录、对话列表、流式对话、路由（/、/c/:id、/login） |
| FlopsMobile | React Native | 移动端聊天与对话，对接同一后端 API |
| FlopsDesktop | Electron + Webpack | 桌面端聊天，并可作本机执行器 |
| **微信助手** | Windows 脚本 + WebSocket | 单例、直连 Server，不代表具体用户；任何用户可加该账号为好友；监听微信消息并转发到 Flops，回复发回微信，按发信人对应已注册用户。计划中。 |

### 前端与 SSE 事件

前端通过 SSE 收到多种事件（如 `thinking`、`tool_start`、`tool_result`、`step_complete` 及文本块、结束/错误/取消等），用于展示「思考中」「正在查某某工具」及逐字回复。**各端开发请统一参考 [docs/STREAMING-FORMAT.md](docs/STREAMING-FORMAT.md)**，其中约定每条 `data` 的 JSON 字段与事件顺序，便于多端表现一致。

### 后端目录分层

`backend/` 按依赖方向分五层（框架 → infra → subsystems → agent → server.py），import 只准往下指，
每个包同一副骨架（`__init__` 公开面、`api.py`、`data.py`、`README.md`）。规则与目录地图见
[docs/BACKEND-LAYOUT.md](docs/BACKEND-LAYOUT.md)，`scripts/check_layers.py` 在 pre-commit 与 CI 里守它。

### 文档里的代码引用

`docs/` 与 `backend/flops_agent/docs/` 里的 Markdown 引用代码统一写成 [`唯一片段`](路径#L行号)：链接文字是目标文件里**恰好出现一次**的一段代码（`def xxx(` / `class Xxx(` / 一行唯一注释），`#L行号` 由片段推算，点开就落到那行。

```bash
python3 scripts/check_doc_refs.py         # 校验：目标存在、片段唯一、行号未漂
python3 scripts/check_doc_refs.py --fix   # 代码改了行号漂了：按片段重算并回写
```

pre-commit 钩子每次提交都跑校验，GitHub Actions（`.github/workflows/doc-refs.yml`）每次 push 也跑，两边共用这一份脚本。

### 覆写标注

继承框架类（`Runner` / `Session` / `Run` / `Agent` …）的产品类，覆写基类方法必须标 `@override`（`typing_extensions.override`，PEP 698）；标了的方法基类里必须真有。框架改名或删方法时，子类当场报错，不会悄悄变成没人调的死代码。Protocol 实现（`FlopsMemory` 这类）不是覆写，不标。

```bash
python3 scripts/check_overrides.py         # 校验
python3 scripts/check_overrides.py --fix   # 给缺标的方法补 @override 并补 import
```

同样进 pre-commit 与 `overrides.yml`。框架自身的 pyright 门槛也开了 `reportImplicitOverride`。

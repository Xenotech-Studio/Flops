# 安装与部署

本页只介绍 **Flops 产品部署**。聊天需要服务端和一个前端；要操作本机文件，还需要一台在线的执行端，桌面端可以同时承担界面与执行端两个角色。

| 组件 | 技术 | 必装？ | 作用 |
| --- | --- | --- | --- |
| 服务端 | FastAPI + Redis | ✅ 必装 | 认证、对话、记忆、模型调用、工具调度 |
| FlopsWeb | Vite + React | 前端选项 | 浏览器里的聊天界面 |
| FlopsDesktop | Electron | 前端及执行端选项 | 桌面聊天界面 + **本机执行端** |
| FlopsMobile | React Native | 可选 | 手机聊天界面 |
| FlopsResourceNode | Electron + Python 运行组件 | 可选 | 把本地 Ollama 模型接进云端 |
| 微信助手 | Windows 脚本 + WebSocket | 可选 | 把微信变成一个对话入口 |

---

## 1. 服务端

先取得 Flops 产品仓库及所需子模块，并启动 Redis。以下命令在**产品仓库根目录**执行：`server.py` 和 `config_sample.py` 均在根目录，启动入口是 `server:app`。

```bash
pip install fastapi uvicorn redis litellm httpx cryptography
# 若要在 Flops 内嵌 FlowDoc 编辑器并经 Flops 代理文档同步/快照/WS，再装：
pip install websockets

cp config_sample.py config.py     # 填模型供应商 Key；config.py 已在 .gitignore 里
uvicorn server:app --host 0.0.0.0 --port 8300 --reload
```

- **Redis**：默认 `localhost:6379`，db=7 用户与对话，db=21 业务数据。
- **模型 Key**：写进 `config.py`，或用环境变量注入。
- **FlowDoc 相关工具**：`read_doc` 走 Playwright 渲染取页，需要 `pip install playwright && playwright install chromium`。

### 让各端连上它

各端都通过一个**基地址**连接服务端，形如 `https://<你的服务端>/api/...`。放在公网时建议前面套一层反向代理并启用 HTTPS（移动端、微信回调、资源节点的 WebSocket 都依赖它）。

## 2. FlopsWeb（浏览器界面）

另开终端，从产品仓库根目录执行：

```bash
cd FlopsWeb && npm install && npm run dev
```

默认 `http://localhost:5173`，通过代理访问后端。路由：`/` 新对话、`/c/:conversationId` 某对话、`/login` 登录。

生产构建：

```bash
yarn build      # 产物在 dist/，交给任意静态服务器
```

## 3. FlopsDesktop（桌面端 + 执行端）

在需要操作本地资源的机器上准备产品源码，另开终端，从产品仓库根目录执行：

```bash
cd FlopsDesktop
git submodule update --init --recursive    # ⚠️ 必做，见下
yarn install
yarn dev
```

::: danger 子模块必须先检出
FlopsDesktop 依赖 `src/userSystem`、`src/flowdoc-editor-core`、`src/flops-chat-ui` 等 git submodule。没检出就装依赖/打包，会报 `Can't resolve '../userSystem/index.js'` 之类的错。

- 单独克隆 **FlopsDesktop 仓库**：取得该仓库及其子模块的访问权限后，克隆代码并执行 `git submodule update --init --recursive`
- 在产品父仓库里使用：取得相关子模块的访问权限后，在**父仓库根目录**执行 `git submodule update --init --recursive`（会递归拉取）
:::

桌面端连接服务端并登录同一个账号后，可注册为执行端。注册上线后，云端就能通过它在你本机执行命令、读写文件、开浏览器；需要本机资源的任务依赖这台执行端在线。

调试工具调用：

```bash
FLOPS_EXEC_STREAM_DEBUG=1 python python_core/runtime.py
```

## 4. FlopsMobile（手机端）

另开终端，从产品仓库根目录执行：

```bash
cd FlopsMobile
npm install
yarn dev ios        # 或 yarn dev android / yarn dev android:real
```

`yarn dev` 会起 Metro 并直接跑应用，不用另开终端。

正式包：

```bash
yarn build                     # Android APK
yarn build android aab         # Android AAB
yarn build android upload      # 构建并上传到后端（需 upload-config.json）
yarn build ios                 # iOS IPA（development export，自行 sideload）
yarn build ios testflight      # iOS IPA（app-store export）+ 自动上传 TestFlight
```

前置条件（Android 签名、iOS 账号与 API Key 配置）见仓库里的移动端文档；这些配置文件名都在 `.gitignore` 里，**不要提交**。

## 5. FlopsResourceNode（本地模型）

在运行本地模型的机器上准备产品源码，另开终端，从产品仓库根目录执行安装命令：

```bash
cd FlopsResourceNode
pip install -r requirements-core.txt
yarn install
```

然后在该目录选择一种启动方式：

```bash
python3 -m frn_kernel     # 无窗口运行方式
# 或使用图形界面，由 Electron 自动拉起 Python 运行组件：
yarn dev
```

- 自动检测并托管本地 Ollama（默认 `127.0.0.1:11434`）。
- 通过 WebSocket 连到服务端的资源节点端点上；
- 连上后，云端就能把本地模型的推理请求转发到你的显卡上。

模型在本地推理，对话上下文与结果仍经过 Flops 服务端。

还带一个 `frn` CLI，可看状态、重启、列模型、自测。

## 6. 微信助手（可选，Windows）

产品根 README 将微信入口标为「计划中」；以下保留已有部署说明，对外可用范围仍待作者确认。

```bash
# 前置：Windows + 微信已登录「小助手账号」（不是你的私人微信）
# 步骤：
# 1. 完全退出微信
# 2. Ctrl + Win + Enter 启动讲述人
# 3. 重新登录微信，进聊天列表，点开任一好友的聊天框，确认讲述人能高亮聊天框
# 4. 运行 flops_wechat.py
```

工作方式：脚本监听微信收到的消息 → 问服务端「发信人是不是已注册用户」→ 是则把消息转给 Flops → 把回复自动键入并发送。会话管理由服务端负责，脚本只转发。

> ⚠️ 微信的操作是**单线程**的，多用户同时使用时响应会变慢。

---

## 部署到一台公网服务器（推荐骨架）

1. 服务端用 systemd / supervisor 常驻，监听内网端口。
2. 前面放 nginx：静态站（FlopsWeb 产物）+ `/api/` 反代到服务端 + WebSocket 升级头。
3. 全站 HTTPS。移动端、微信回调、资源节点 WebSocket 都要求安全上下文。
4. 桌面端、资源节点各自在有显卡/需要碰文件的那台机器上跑，连到这台服务器。

::: warning 待作者补充
1. **是否需要官方 Docker Compose / 一键部署脚本**？目前每一步都是手工命令。
2. **最低配置**（CPU/内存/是否必须 Redis 7+ / 服务端能否跑 Windows）—— 需要实测结论，不编。
3. 是否提供**官方托管实例**供人直接体验（现文档统一用 `<你的服务端>` 占位）。
4. 微信助手里「小助手账号」的注册与风控说明，是否要单独出一页。
:::

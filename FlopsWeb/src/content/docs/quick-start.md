# 快速开始

这条路线带你跑起 **Flops 产品：服务端 + Redis + 一个前端 + 一台执行端（你自己的机器）**。

想先跑框架？见 [flops-agent 文档](https://flops-agent.xenotech.studio)。 框架站刚上线，仓库仍是私有。

## 1. 启动服务端和 Web 前端

前置：Python 3.10+、Node（前端与桌面端）、Redis。

先取得 **Flops 产品仓库**及所需子模块。以下服务端命令在产品仓库根目录执行，`server.py` 就在该目录；不是在 `backend/` 下执行。

```bash
# 在 Flops 产品仓库根目录启动服务端
pip install fastapi uvicorn redis litellm httpx cryptography
cp config_sample.py config.py         # 在 config.py 里填模型供应商的 Key
uvicorn server:app --host 0.0.0.0 --port 8300 --reload
```

另开终端，从产品仓库根目录启动 Web 前端：

```bash
cd FlopsWeb && npm install && npm run dev
```

- **Redis**：默认 `localhost:6379`，db=7 存用户与对话，db=21 存业务数据。
- **模型 Key**：写进 `config.py`（该文件在 `.gitignore` 里），也可以用环境变量注入。
- **前端**：默认 `http://localhost:5173`，路由 `/`（新对话）、`/c/:conversationId`、`/login`，通过代理访问后端。

## 2. 接入一台执行端

在需要读写文件、运行命令的那台机器上准备好产品仓库，另开终端，从产品仓库根目录执行：

```bash
cd FlopsDesktop
git submodule update --init --recursive
yarn install
yarn dev
```

把 Web 和桌面端连接到同一个服务端，登录同一个账号。桌面端注册上线后，Flops 才能通过它操作这台机器上的文件和程序。

## 3. 确认产品链路跑通

1. 在 Web 里发送一条消息，确认能收到流式回复。
2. 问助手「现在有哪些设备在线」，确认目标电脑已作为执行端出现。
3. 指定这台执行端，让助手在工作区创建一个 `hello-flops.txt`，再到本机核对内容和路径。

**Agent 循环在服务端运行，本地操作由执行端完成。** 执行端需要保持在线；返回给助手的文件内容或工具结果会经过服务端。

各端完整配置见 [安装与部署](/docs/install)；技能、文档和子代理的操作见 [上手 Tutorial](/docs/tutorial)。

::: warning 待作者补充
1. 是否需要一条「**完全不懂技术的用户**也能跑」的一键脚本（Docker Compose / 安装包）？目前所有路径都需要命令行。
2. 官方托管实例是否要写进文档（现写法为占位 `<你的服务器>`）。若要写，请给出正式域名与可用性承诺。
3. 最低硬件要求、Redis 版本下限、是否支持 Windows 直接跑服务端 —— 需要实测结论。
:::

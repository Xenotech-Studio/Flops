---
title: 开始开发
group: 开始开发
order: 1
section: contribute
---
# 开始开发

本页帮助贡献者从零拉起 **Flops 产品源码**开发环境。使用产品见 [使用文档](/docs)，网页与资源节点接入见 [开发者区](/docs/build)，独立框架见 [flops-agent 文档](https://flops-agent.xenotech.studio)，许可证与贡献边界见 [许可证与贡献](/docs/license)。

---

## 1. 获取源码与子模块

克隆主仓后，在**仓库根目录**递归检出全部子模块（后端、`FlopsDesktop`、`FlopsMobile`、`FlopsResourceNode`、`wechat_auto` 与前端共享子模块）：

```bash
git submodule update --init --recursive
```

- `.gitmodules` 默认使用 GitHub SSH 地址，检出对应子模块需要相应仓库访问权限；公开范围与版本状态以实际仓库为准。
- 共享前端模块（`flowdoc-editor-core`、`flops-chat-ui`、`flowtask-core`、`cocoder-ui-core`）同时固定在 `FlopsWeb/src/` 与 `FlopsDesktop/src/`，提交时保持两端指针一致。

---

## 2. 基础环境检查和解决

以下仅检查与安装**系统层前置环境**（项目具体依赖包在第 3 节统一安装）。按依赖类型切换查看检查命令与缺失时的解决方法：

:::: tabs 基础环境检查和解决
::: tab Git
**检查**

```bash
git --version
git submodule status --recursive   # 行首带 - 表示子模块未检出
```

**缺失或未就绪时解决**

- 缺 Git：按系统安装 Git，并配置对 GitHub 仓库的 SSH 访问权限。
- 有未检出子模块：回到仓库根目录重新执行 `git submodule update --init --recursive`。
:::
::: tab Node.js 与包管理器
**检查**

```bash
node -v
node -p "process.platform + ' ' + process.arch"
npm -v
yarn -v
```

**缺失或版本不符时解决**

- **Node.js**：安装 Node.js；开发 `FlopsMobile` 需 `>= 22.11.0`。Windows ARM64（自 `FlopsDesktop` 提交 `2163938d` 起）直接使用 ARM64 原生 Node.js。
- **Yarn 1**：`FlopsDesktop`、`FlopsMobile`、`FlopsResourceNode` 使用 Yarn 1（锁定 `yarn@1.22.22`），可通过 `corepack enable` 或系统方式安装。
- 根仓与 `FlopsWeb` 用 `npm`，其余端用 `Yarn 1`，不要混用。
:::
::: tab Python
**检查**

```bash
python3 --version        # Windows 可用 python --version
python3 -m pip --version
```

**缺失或多环境冲突时解决**

- 安装 Python 3（后端 CI 基准为 Python 3.10；后端、`FlopsDesktop/python_core` 与 `FlopsResourceNode/frn_kernel` 均依赖 Python 3）。
- 本机有多个 Python / conda / venv 时，记下目标解释器绝对路径，在第 3 节安装与启动 `FlopsDesktop` 时用 `PYTHON_EXECUTABLE` 指定同一环境。
:::
::: tab 原生编译工具
仅开发 `FlopsDesktop` 需要（Linux 自动跳过原生构建）。

**检查**

```powershell
# Windows（PowerShell）
node -p "process.arch"
$comp = if ((node -p "process.arch") -eq "arm64") { "Microsoft.VisualStudio.Component.VC.Tools.ARM64" } else { "Microsoft.VisualStudio.Component.VC.Tools.x86.x64" }
& "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe" -latest -products * -requires $comp -property installationPath
```

```bash
# macOS
xcode-select -p
xcrun clang++ --version
xcrun swiftc --version   # 可选：调试 macOS 原生录音 voice-capture 时需要
```

**缺失时安装与解决**

- **Windows x64**：安装 Visual Studio / Build Tools，勾选「使用 C++ 的桌面开发」、**Windows SDK**（Windows 10/11 SDK）与 `Microsoft.VisualStudio.Component.VC.Tools.x86.x64`。
- **Windows ARM64**（自 `FlopsDesktop` 提交 `2163938d` 起支持原生 ARM64 构建；更早提交仅支持 `x64`）：勾选「使用 C++ 的桌面开发」、**Windows SDK** 与 `Microsoft.VisualStudio.Component.VC.Tools.ARM64`。开发态缺工具链仍可启动主界面，但系统音量压低与桌面控制（Computer Use）两项能力不可用。
- **macOS（arm64 / x64）**：运行 `xcode-select --install` 安装 Xcode Command Line Tools；首次编译需联网由 `node-gyp` 缓存 Electron 头文件（`https://electronjs.org/headers`）。
:::
::: tab Redis 与可选工具
**检查**

```bash
redis-server --version   # 后端运行与 POSIX 隔离测试必需
ollama --version         # 可选：仅 FlopsResourceNode 本地模型推理需要
```

**缺失时安装与解决**

- **Redis**：macOS 用 `brew install redis`；Linux 装系统 `redis-server`（x86_64 也可在第 3 节运行 `scripts/setup_local_ci.sh` 安装用户态 `redis-server`）；Windows 本地后端需自备 Redis，POSIX 隔离测试需在 WSL / Linux / macOS 运行。
- **可选工具（按需）**：`FlopsMobile` 需 Xcode（iOS）或 JDK + Android SDK（Android），见 `FlopsMobile/README.md`；`FlopsResourceNode` 本地模型需 Ollama，见 `FlopsResourceNode/README.md`。
:::
::::

---

## 3. 安装依赖包

完成前置环境准备后，按要开发的组件安装项目依赖包：

- **后端与根仓检查工具（仓库根目录）**：macOS / Linux 推荐一键初始化隔离 Python 3.10 venv、`pyright`、本地开发密钥与初始 `config.py`（不覆盖已有配置）：
  ```bash
  bash scripts/setup_local_ci.sh
  ```
  或手动安装：
  ```bash
  npm install                                                           # 根仓 pyright 等检查工具
  pip install fastapi uvicorn redis litellm httpx cryptography          # 后端最小运行依赖
  pip install websockets                                                # 可选：内嵌 FlowDoc 代理
  pip install -r requirements-search.txt && playwright install chromium # 可选：网页搜索/阅读
  ```
- **`FlopsWeb`**：`cd FlopsWeb && npm install`
- **`FlopsDesktop`**（`yarn` 不装 Python 依赖；须在同一 Python 环境中安装并用绝对路径设 `PYTHON_EXECUTABLE`，Windows PowerShell 写法见 `FlopsDesktop/README.md`）：
  ```bash
  cd FlopsDesktop && yarn install
  export PYTHON_EXECUTABLE="$(python3 -c 'import sys; print(sys.executable)')"
  "$PYTHON_EXECUTABLE" -m pip install -r python_core/requirements.txt
  "$PYTHON_EXECUTABLE" -c "from python_core.client import srp_client; from python_core.shared.service.server import run_server; import websocket"
  ```
- **`FlopsMobile`**：`cd FlopsMobile && yarn install`
- **`FlopsResourceNode`**：`cd FlopsResourceNode && yarn install && pip install -r requirements-core.txt`（可选 CLI 补全：`pip install -r frn_cli/requirements.txt`）

---

## 4. 配置 Git 提交前检查

完成第 3 节根目录 `npm install` 与 Python 环境准备后，在仓库根目录启用主仓本地钩子（每个 clone 配置一次，不随 clone/pull 自动生效；若执行过 `setup_local_ci.sh` 且此前未设 `core.hooksPath` 则已自动配置）：

```bash
git config core.hooksPath scripts/git-hooks
```

**子模块独立配置（必填）**：`FlopsDesktop`、`FlopsMobile`、`FlopsResourceNode` 等子模块是独立 git 仓库，主仓本地 `core.hooksPath` **不会**自动传播到子仓。每台机器需额外配置一次全局 `commit-msg` 钩子以覆盖子模块（个人钩子叠加 `flops.hooks.extfile` 见仓库根 `README.md`）：

```bash
mkdir -p ~/.git-hooks-global
cp scripts/git-hooks/commit-msg ~/.git-hooks-global/commit-msg
chmod +x ~/.git-hooks-global/commit-msg
git config --global core.hooksPath ~/.git-hooks-global
```

**本地 hooks 与远端 CI 的区别**：

- **本地 Git hooks（`scripts/git-hooks/`）**：在提交/推送前即刻检查暂存区。`pre-commit` 运行测试数据库隔离、命中范围时的 `pyright strict`、文档引用、FlowDoc 协议同步、`@override` 与 `backend/` 分层；`commit-msg` 校验 Conventional Commits；`pre-push` 检查变动子模块指针在远端可达。其中**测试数据库隔离仅在本地运行**（Windows 本地跳过），Windows（Git for Windows）需开启系统「开发者模式」以支持暂存区导出软链。
- **远端 GitHub Actions CI（`.github/workflows/`）**：每次 push / PR 自动复核 `commit-message`、`strict-types`、`doc-refs`、`overrides`、`layers` 与 `submodule-reach`（不跑本地专用的数据库隔离检查）。不要用 `--no-verify` 绕过本地钩子。

---

## 5. 启动开发、排障与验证

| 组件 | 目录 | 启动命令 |
| --- | --- | --- |
| 后端服务 | 仓库根目录 | `uvicorn server:app --host 0.0.0.0 --port 8300 --reload`（离服本地启动见 `docs/devdoc/LOCAL-DEV-BOOT.md`） |
| `FlopsWeb` | `FlopsWeb/` | `npm run dev`（默认 `http://localhost:5173`） |
| `FlopsDesktop` | `FlopsDesktop/` | `yarn dev` |
| `FlopsMobile` | `FlopsMobile/` | `yarn dev ios` 或 `yarn dev android` |
| `FlopsResourceNode` | `FlopsResourceNode/` | `yarn dev` 或 `python3 -m frn_kernel` |

`FlopsDesktop` 的 `yarn install` 不编原生模块；执行 `yarn dev` 时会经 `yarn start` 的 **`prestart`** 编译本机原生辅助模块（macOS 4 项 `.node`，Windows 2 项 `.exe`），通过后才启 webpack 与 Electron。

### 常见故障提示

| 现象 / 缺失项 | 实际行为与处理 |
| --- | --- |
| **Windows x64 缺 MSVC / Windows SDK** | 默认严格模式，`prestart` 直接中止。补装 `VC.Tools.x86.x64` 与 Windows SDK 后，可单跑 `node scripts/build-system-volume.cjs` 与 `node scripts/build-computer-use.cjs` 验证。 |
| **Windows ARM64 缺 MSVC ARM64**（自 `FlopsDesktop` `2163938d` 起） | 开发态降级：复用已有合规 ARM64 `.exe`，否则警告跳过并**仍可启动主界面，但两项能力不可用**——录音系统音量压低禁用、桌面控制（Computer Use）在设置页显示「不可用 / 原生助手未就绪」且禁止开启（`/health` 返回 `native_helper_missing`）。补装 `VC.Tools.ARM64` + Windows SDK 重跑即可；传 `--strict` 或设 `FLOPS_SYSTEM_VOLUME_STRICT=1` / `FLOPS_COMPUTER_USE_STRICT=1` 可改为缺工具即报错。 |
| **macOS 缺 Xcode CLT 或离线无 Electron 头文件** | `prestart` 在 `node-gyp` 或 `xcrun clang++` 中止。装 CLT 并联网完成首次编译；开发期未跑 `yarn build:voice-capture` 仅原生录音报 `helper-not-built`。 |
| **`FlopsDesktop` 缺 Python 依赖或错环境** | Core 启动失败或登录延迟导入报 `ModuleNotFoundError`。设置绝对路径 `PYTHON_EXECUTABLE` 并重跑第 3 节导入检查。 |
| **后端测试缺 `redis-server`** | 根 `conftest.py` 直接终止测试，不回退业务 Redis。按第 2 节补装。 |

### 验证命令与延伸阅读

```bash
# 仓库根目录：测试与质量门禁
python -m pytest backend/tests
python backend/tests/server_golden_harness.py --check
python backend/tests/steward_golden_harness.py --check
python scripts/check_doc_refs.py && python scripts/check_overrides.py && python scripts/check_layers.py
bash scripts/check_strict_types.sh
python scripts/check_test_database_isolation.py   # 需 POSIX + redis-server

# FlopsWeb/：文档或前端改动后构建验证
cd FlopsWeb && npm run build
```

延伸阅读：同侧栏《架构说明》《设备与身份》《LLM 调用链路与供应商接入点》，仓库内 `README.md`、`docs/devdoc/BACKEND-LAYOUT.md`、`docs/devdoc/CHAT-REQUEST-WALKTHROUGH.md`、`docs/devdoc/TEST-DATABASE-ISOLATION.md`、`FlopsDesktop/README.md`、`FlopsDesktop/docs/build-mac.md`、`FlopsMobile/README.md`、`FlopsResourceNode/README.md`，以及 [许可证与贡献](/docs/license)。

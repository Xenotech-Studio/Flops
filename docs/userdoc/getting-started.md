---
title: 开始开发
group: 开始开发
order: 1
section: contribute
---
# 开始开发

本页帮助产品贡献者快速拉起 **Flops 产品源码**开发环境。使用指南见 [使用文档](/docs)，网页与资源节点接入见 [开发者区](/docs/build)，独立框架请前往 [flops-agent 文档](https://flops-agent.xenotech.studio)，许可证与贡献边界见 [许可证与贡献](/docs/license)。

---

## 1. 克隆与子模块

产品主仓包含后端、`FlopsWeb/` 以及多个 git submodule（`backend/flops_agent`、`backend/subsystems/user_system`、`backend/infra/flow_upload`、`FlopsDesktop`、`FlopsMobile`、`FlopsResourceNode`、`wechat_auto` 与前端共享子模块）。首次克隆后，在**仓库根目录**递归检出：

```bash
git submodule update --init --recursive
```

- `.gitmodules` 默认使用 GitHub SSH 地址，检出对应子模块需要具备相应仓库的访问权限；具体公开范围与版本状态以实际仓库为准。
- 四个共享前端模块（`flowdoc-editor-core`、`flops-chat-ui`、`flowtask-core`、`cocoder-ui-core`）同时固定在 `FlopsWeb/src/` 与 `FlopsDesktop/src/`，提交时保持两端指针一致。
- `FlopsDesktop` 执行 `yarn install` 时会尝试自动补拉其内部子模块，失败时请检查权限并手动执行上述命令。

---

## 2. 基础依赖与包管理器

各目录沿用各自现有的包管理器，不要混用：

| 目录 | 包管理器 | 必需运行时 / 工具 | 可选依赖 |
| --- | --- | --- | --- |
| 仓库根目录（后端） | `npm`（安装 `pyright`） | Node.js、Python 3（CI 基准 3.10）、Redis（`redis-server`） | Playwright Chromium（网页搜索/阅读工具） |
| `FlopsWeb/` | `npm` | Node.js | — |
| `FlopsDesktop/` | `Yarn 1` | Node.js、Python 3、本机 C++/ObjC++ 编译工具（见下节） | Swift 工具链（macOS 原生录音 `voice-capture`） |
| `FlopsMobile/` | `Yarn 1` | Node.js `>= 22.11.0` | Xcode（iOS）、JDK + Android SDK（Android） |
| `FlopsResourceNode/` | `Yarn 1` | Node.js、Python 3 | 本地 Ollama（本地模型推理） |

首次克隆建议在根目录启用仓库提交前检查（详细配置与子模块钩子见仓库根 `README.md`）：

```bash
npm install
git config core.hooksPath scripts/git-hooks
```

---

## 3. 桌面端编译工具（Windows 与 macOS）与检查

`FlopsDesktop` 的原生辅助模块位于 `FlopsDesktop/native/`，不随仓库分发编译产物，在本机编译。

### Windows（x64 与 ARM64）

安装 **Visual Studio** 或 **Visual Studio Build Tools**，勾选「**使用 C++ 的桌面开发**」工作负载与 **Windows SDK**（Windows 10/11 SDK），并按本机架构勾选对应 MSVC 组件：

- **Windows x64**：`Microsoft.VisualStudio.Component.VC.Tools.x86.x64`（编译 `bin/x64/` 下的 `system-volume.exe` 与 `computer-use.exe`）。
- **Windows ARM64**（自 `FlopsDesktop` 提交 `2163938d` 起支持原生 ARM64 构建；更早提交仅支持 `x64`）：`Microsoft.VisualStudio.Component.VC.Tools.ARM64`，可直接使用 ARM64 原生 Node.js，编译 `bin/arm64/` 下的原生 ARM64 PE 二进制（脚本自动依次尝试 `vcvarsall.bat` 的 `arm64` / `amd64_arm64` / `x86_arm64`，并做 PE 架构校验）。

**Windows 检查命令（PowerShell）：**

```powershell
node -v; node -p "process.arch"

# 按本机架构替换为 VC.Tools.x86.x64 或 VC.Tools.ARM64
$comp = if ((node -p "process.arch") -eq "arm64") { "Microsoft.VisualStudio.Component.VC.Tools.ARM64" } else { "Microsoft.VisualStudio.Component.VC.Tools.x86.x64" }
$vs = & "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe" -latest -products * -requires $comp -property installationPath
$vs

# 在 FlopsDesktop/ 下单步验证两项原生构建
cd FlopsDesktop
node scripts/build-system-volume.cjs
node scripts/build-computer-use.cjs
```

### macOS（arm64 与 x64）

安装 **Xcode Command Line Tools**（用于 `xcrun clang++`、`node-gyp` 编译四项 `.node` 原生模块，以及 `codesign` 临时签名；首次编译需联网由 `node-gyp` 缓存 Electron 头文件）：

```bash
xcode-select --install
```

**macOS 检查命令：**

```bash
xcode-select -p
xcrun clang++ --version
xcrun swiftc --version   # 可选：调试原生录音（yarn build:voice-capture）时需要

cd FlopsDesktop
yarn build:native-scroll
node scripts/build-system-volume.cjs
yarn build:mac-workspace-keys
yarn build:computer-use
```

### Linux

`FlopsDesktop` 的四项原生构建脚本在 Linux 上自动跳过；后端、Web 与测试套件可正常开发验证。

---

## 4. Python 依赖

三个运行组件各有独立依赖范围：

- **后端与主仓测试（仓库根目录）**：
  - macOS / Linux 推荐一键初始化（创建隔离 Python 3.10 venv、`pyright`、临时本地密钥及未存在时的 `config.py`，绝不覆盖已有配置）：
    ```bash
    bash scripts/setup_local_ci.sh
    ```
  - 或手动安装最小后端依赖：`pip install fastapi uvicorn redis litellm httpx cryptography`（内嵌 FlowDoc 代理加 `websockets`；网页搜索/阅读工具另装 `pip install -r requirements-search.txt && playwright install chromium`）。离服本地启动 `server.py` 的环境变量配置见仓库 `docs/devdoc/LOCAL-DEV-BOOT.md`。
- **`FlopsDesktop` 本地执行端**：`yarn` 不安装 Python 依赖，源码运行需安装 `FlopsDesktop/python_core/requirements.txt`。建议使用绝对路径 `PYTHON_EXECUTABLE` 确保安装与启动命中同一环境，并做导入检查（登录加密为延迟导入，仅跑 `runtime.py --help` 测不出缺失）：
  ```bash
  # macOS / Linux（Windows PowerShell 写法见 FlopsDesktop/README.md）
  cd FlopsDesktop
  export PYTHON_EXECUTABLE="$(python3 -c 'import sys; print(sys.executable)')"
  "$PYTHON_EXECUTABLE" -m pip install -r python_core/requirements.txt
  "$PYTHON_EXECUTABLE" -c "from python_core.client import srp_client; from python_core.shared.service.server import run_server; import websocket"
  ```
- **`FlopsResourceNode`**：在 `FlopsResourceNode/` 下执行 `pip install -r requirements-core.txt`（可选 CLI 补全：`pip install -r frn_cli/requirements.txt`）。

---

## 5. 启动开发与 `prestart` 构建时机

| 组件 | 目录 | 安装依赖 | 启动开发 |
| --- | --- | --- | --- |
| 后端服务 | 仓库根目录 | `bash scripts/setup_local_ci.sh`（或上节 `pip`） | `uvicorn server:app --host 0.0.0.0 --port 8300 --reload` |
| `FlopsWeb` | `FlopsWeb/` | `npm install` | `npm run dev`（默认 `http://localhost:5173`） |
| `FlopsDesktop` | `FlopsDesktop/` | `yarn install` + 安装 `python_core/requirements.txt` | `yarn dev` |
| `FlopsMobile` | `FlopsMobile/` | `yarn install` | `yarn dev ios` 或 `yarn dev android` |
| `FlopsResourceNode` | `FlopsResourceNode/` | `yarn install` + `pip install -r requirements-core.txt` | `yarn dev` 或 `python3 -m frn_kernel` |

**`FlopsDesktop` 的 `prestart` 构建时机：**

- `yarn install` **不会**编译原生模块，也**不会**安装 Python 依赖。
- 执行 `yarn dev` 时，会先通过 `yarn start` 触发 **`prestart`**，按顺序运行 `build-native-scroll.cjs`、`build-system-volume.cjs`、`build-mac-workspace-keys.cjs`、`build-computer-use.cjs`；全部完成后才启动 `webpack serve`（`localhost:4000`）并拉起 Electron 与 `python_core/runtime.py`。
- 直接跑 `yarn start` / `yarn electron` 也会触发同一组原生构建；打包（`yarn build` / `yarn build quick`）在 `beforePack` 中按目标平台再次构建（macOS 还会额外构建 `flops-voice-capture`）。

---

## 6. 缺少工具或依赖时的常见表现

| 场景 | 实际表现与处理 |
| --- | --- |
| **Windows x64 缺 MSVC 或 Windows SDK** | 默认严格模式：`prestart` 直接报错中止，不会启动 webpack 与 Electron。补装 `VC.Tools.x86.x64` 与 Windows SDK 后重试。 |
| **Windows ARM64 缺 MSVC ARM64**（自 `FlopsDesktop` `2163938d` 起） | 开发态默认**诚实降级**：若已有通过 PE 校验的 ARM64 `.exe` 则直接复用；否则打印警告并跳过编译，**`yarn dev` 仍可启动主界面，但两项能力不可用**——录音期间系统音量压低禁用，桌面控制（Computer Use）在设置页显示「不可用 / 原生助手未就绪」且禁止开启、`/health` 返回 `native_helper_missing`。补装 `VC.Tools.ARM64` + Windows SDK 后重跑即可恢复；需要缺工具直接失败时，传 `--strict` 或设 `FLOPS_SYSTEM_VOLUME_STRICT=1` / `FLOPS_COMPUTER_USE_STRICT=1`。若工具链已安装但编译/SDK 本身报错，仍会直接中止。 |
| **macOS 缺 Xcode CLT 或离线无 Electron 头文件缓存** | `prestart` 在 `node-gyp` 或 `xcrun clang++` 阶段直接报错中止。安装 CLT 并确保首次编译可访问 `https://electronjs.org/headers`。开发期未执行 `yarn build:voice-capture` 仅原生录音报 `helper-not-built`。 |
| **`FlopsDesktop` 缺 Python 依赖或选错解释器** | Core 启动失败，或在登录 SRP 等延迟导入路径报 `ModuleNotFoundError`。用绝对路径设置 `PYTHON_EXECUTABLE` 并跑上节导入检查。 |
| **后端测试缺 `redis-server`** | 根 `conftest.py` 直接终止测试（不回退业务 Redis）。macOS 运行 `brew install redis`，Linux x86_64 可由 `scripts/setup_local_ci.sh` 安装用户态 `redis-server`。 |

---

## 7. 验证命令与延伸阅读

```bash
# 仓库根目录：测试与质量检查
python -m pytest backend/tests
python backend/tests/server_golden_harness.py --check
python backend/tests/steward_golden_harness.py --check
python scripts/check_doc_refs.py
python scripts/check_overrides.py
python scripts/check_layers.py
bash scripts/check_strict_types.sh
python scripts/check_test_database_isolation.py   # 需 POSIX + redis-server

# FlopsWeb/：改动文档或前端后构建验证
cd FlopsWeb && npm run build
```

**延伸阅读：**

- 同区贡献者文档：侧栏中的《架构说明》《设备与身份》《LLM 调用链路与供应商接入点》。
- 仓库内详细参考：`README.md`、`docs/devdoc/BACKEND-LAYOUT.md`、`docs/devdoc/CHAT-REQUEST-WALKTHROUGH.md`、`docs/devdoc/TEST-DATABASE-ISOLATION.md`、`docs/devdoc/LOCAL-DEV-BOOT.md`、`FlopsDesktop/README.md`、`FlopsDesktop/docs/build-mac.md`、`FlopsMobile/README.md`、`FlopsResourceNode/README.md`。
- 许可证与贡献边界：[许可证与贡献](/docs/license)。

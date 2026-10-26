# 图 1：对话组织与真实素材来源

图 1 通过 `figure-1.html?lang=zh|en&theme=light|dark` 生成。保留透明背景、电脑三栏、1440×900 桌面逻辑视口、240px 文件树、600px 工作区及原有设备外壳。产品界面按真实亮/暗色配色绘制，设备外壳保持原样。未 commit 或 push。

## 亮色 token 来源

路径均相对仓库根目录，行号对应本次核对的工作区版本：

| 区块 | 来源（文件:行号）与取值 |
| --- | --- |
| 手机聊天背景、表面、输入框 | `FlopsMobile/src/theme/appColors.ts:110`、`:135–153`：iOS `chatScreenBackground=#f9fafb`、`surface/inputBg/composerModernBg=#ffffff` |
| 手机文字、边框 | `FlopsMobile/src/theme/appColors.ts:158–180`、`:216`：主文字 `#111827`、标题 `#0f172a`、次文字 `#374151`、弱文字 `#6b7280`、边框 `#e5e7eb`、输入细边 `rgba(0,0,0,0.10)` |
| 手机工具卡、用户气泡、发送按钮 | `FlopsMobile/src/theme/appColors.ts:182–199`：工具底 `#f5f5f5`、徽章底 `#e5e5e5`、边框 `#d4d4d4`；气泡 `#1c1c1c/#f0f0f0`；发送底 `#374151`。亮色主题的用户气泡仍是深底浅字，两端示意图统一使用这组气泡色 |
| 桌面背景、面板、文字、边框 | `FlopsDesktop/src/app.css:27–36`：`--color-bg=#ffffff`、`--color-bg-muted=#f3f4f6`、正文 `#262626`、弱文字 `#525252`、边框 `#e5e5e5` |
| 代码高亮 | `FlopsDesktop/src/cocoder-ui-core/lib/cocoderThemes.js:68–91`：Modern Light 蓝色关键字 `#0000FF`、字符串 `#A31515`、函数 `#795E26`、变量 `#001080`、注释 `#008000`、黑色标点、白底及 4% 黑色当前行。按 Dark/Light 语义 token 配对替换，不使用反相滤镜 |
| 桌面终端 | `FlopsDesktop/src/cocoder-ui-core/components/CocoderTerminal.jsx:21–25`：LIGHT_THEME 背景 `#ffffff`、前景 `#262626` |
| 桌面真实 ExecCommandCard | `FlopsDesktop/src/flops-chat-ui/chat-ui.css:615–618`、`:1033–1046`、`:1090–1098`：复用组件自身亮色规则，包括浅灰卡片、徽章、命令字色与绿色提示符；暗色继续使用该文件的 data-theme 规则 |

主题缺省/非法参数保留原来的暗色效果。文档引用 `-light.svg`，`Docs.jsx` 共用正则覆盖 `system-structure` 与 `usage-cross-device`（含 `-en`），暗色时换成 `-dark.svg`。共用图片组件还订阅系统主题变化，补足偏好上下文仅在模式变化时重算的限制。

## 两端一致的消息序列

手机和电脑右侧均为五块，内容与顺序相同：

1. 用户：帮我检查家里电脑上的项目，必要时调用 Codex，跑完测试告诉我结果，先不要提交代码。
2. agent（唯一带 Flops 标识）：我来检查一下项目，先跑一遍测试看看当前状态。
3. 工具：真实 ExecCommandCard 静态展开态，展示 pytest 命令、成功、真实结果 `42 passed in 0.07s`、收起按钮；卡片下标明 pytest 耗时 0.07s。
4. agent（无标识）：42 项测试全部通过。
5. agent（无标识）：这组测试通过，未发现需要修改的地方。没有修改或提交代码。

总结限于展示的测试组，不声称已检查整个项目或调用了 Codex。没有添加未经执行的读取文件或 git 状态工具卡片。输入区已有的 Flops 产品/选择器文字不是 agent 消息标识，保持原样。

## 项目名与真实性

**目录名为示意，代码与输出取自真实文件/真实运行。** 工作区标签、电脑会话标签、树根和手机会话标题统一为 `my-app`。卡片中的 `my-app/python_core/tests/test_terminal_text.py` 对应仓库真实文件 `FlopsDesktop/python_core/tests/test_terminal_text.py`。仅映射项目根目录名称，不改真实文件名、代码或测试结果；`terminal_text.py` 是实际模块名，不是遗留项目名。

沿用已有真实运行日志 `figure-1-verification/terminal-density-output.txt`，本轮没有重新运行 pytest 或伪造新耗时。该日志的原执行命令为：

```sh
PYTHONDONTWRITEBYTECODE=1 python -m pytest FlopsDesktop/python_core/tests/test_terminal_text.py -v -p no:cacheprovider
```

图中为便于阅读调整参数顺序、隐藏禁止写入字节码的环境变量，并使用上述示意路径。0.07s 是日志记录的 pytest 耗时，不是工具执行器的墙钟耗时，因此没有填入组件的 `executor_elapsed_seconds`。

| 区块 | 真实来源与呈现方式 |
| --- | --- |
| 编辑器 | `FlopsDesktop/python_core/tests/test_terminal_text.py:196–223`，连续 28 行，验证逐字一致。第 202 行浅色当前行。长行沿原宽度裁切 |
| 语法配色 | `FlopsDesktop/src/cocoder-ui-core/lib/cocoderThemes.js` 的 Modern Dark 色值；使用 Python tokenize 分词，不是完整 CodeMirror 运行时 |
| 文件树 | `figure-1-verification/tree-paths.json` 中 23 个真实路径加 my-app 示意根节点，共 24 个；生成器检查文件存在性 |
| 终端 | `figure-1-verification/terminal-density-output.txt` 的最后 8 条详细测试与原始总结；重复真实路径前缀仅在视觉上隐藏，原文仍在 DOM 和日志中 |
| 两端工具卡片 | `FlopsDesktop/src/flops-chat-ui/ToolBlock/cards/ExecCommandCard.jsx` 及 `ToolCardFrame.jsx`；`card-entry.jsx` 直接调用真实 React 组件的 `renderToStaticMarkup`，引用真实 `chat-ui.css`。两端复用同一份 markup，手机仅调整容器尺寸和命令换行 |
| 工具输出 | 从真实日志最后一行摘取 `42 passed in 0.07s`，只去掉 pytest 分隔用等号，避免窄屏裁切结果 |
| 对话文本 | 本次指定的用户请求，以及基于已有真实测试结果编写的说明；不是历史远程 Flops 会话逐字实录 |

展开/收起控件保留真实组件的静态展开形态，没有接通交互或 Flops 消息流。模型选择器保留原有 `current-backend-model` 标签，不声称实际调用该模型。

## 验证与截图

`npm run build` 成功（包含文档同步与 42 篇预渲染）。构建现有警告包括 Editor.jsx 重复 onFocus、动态/静态混合导入和大包体积。

`verify-figure-1.mjs` 对中英文、亮暗四种组合验证：代码与已有真实日志逐字核对、消息一致性、三栏及终端几何、内容可见性、透明背景、手机和终端背景色、代码关键字色，无页面 JS 错误。`checks.json` 保存测量结果。

`capture-docs-figure-1.mjs` 启动独立随机端口 Vite preview，加载实际构建的应用（保留应用脚本），在 `/docs/what-is-flops`、`/en/docs/what-is-flops` 点击真实主题按钮，在同一页面切换亮/暗，并验证跟随系统的即时变化。图 1 和图 2 同时检查；实际 `<img src>`、完整 URL、HTTP 状态记录在 `figure-1-verification/docs-theme-evidence.json`。

- 本地应用实拍：`figure-1-verification/docs-{zh,en}-{light,dark}.png`
- 透明图验收：`figure-1-verification/{zh,en}-{light,dark}.png`
- 正式资源（每项均有 PNG 与内嵌 PNG 的 SVG，1700×1100）：
  - `../public/docs-img/usage-cross-device-light.{png,svg}`
  - `../public/docs-img/usage-cross-device-dark.{png,svg}`
  - `../public/docs-img/usage-cross-device-en-light.{png,svg}`
  - `../public/docs-img/usage-cross-device-en-dark.{png,svg}`

旧无主题后缀资源已删除；旧静态验证副本及比较页的引用已迁移。早期 `docs-what-is-flops-*.png`、`docs-measurements.json` 和静态 HTML 仅保留为历史记录，当前验收以 docs-theme-evidence.json 和 docs-{zh,en}-*.png 为准。未部署或验证线上。

从仓库根目录复现：

```sh
PLAYWRIGHT_MODULE=/tmp/flops-system-figure/browser/node_modules/playwright/index.mjs node FlopsWeb/docs-assets/render-figure-1.mjs
PLAYWRIGHT_MODULE=/tmp/flops-system-figure/browser/node_modules/playwright/index.mjs node FlopsWeb/docs-assets/verify-figure-1.mjs
(cd FlopsWeb && npm run build)
PLAYWRIGHT_MODULE=/tmp/flops-system-figure/browser/node_modules/playwright/index.mjs node FlopsWeb/docs-assets/capture-docs-figure-1.mjs
```

`PLAYWRIGHT_MODULE` 可替换为本机 Playwright 的绝对入口路径；已安装可直接导入的 playwright 时可省略。

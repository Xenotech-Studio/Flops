# 图 1：对话组织与真实素材来源

本轮只修改 `FlopsWeb/docs-assets/` 与 `FlopsWeb/public/docs-img/`，没有 commit、push 或运行 `npm run build`。保留透明背景、电脑三栏、1440×900 桌面逻辑视口、240px 文件树、600px 工作区及原有设备外壳。产品界面保持原有深色，透明图分别放在亮色、暗色页面上验收。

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

独立 `file://` HTML + Playwright，无 Vite 服务、无应用构建。`figure-1-verification/checks.json` 记录中英文结果：两端均为 `user → assistant → tool → assistant → assistant`；消息标识数均为 `[0,1,0,0,0]`；两端文本相同；真实卡片与收起控件存在；全部消息位于输入框上方；三个项目标签均为 my-app；代码与日志核对通过；三栏尺寸、终端尺寸和可见性保持；无页面横向溢出或 JS 错误。

- 亮色页面实拍：`figure-1-verification/docs-what-is-flops-light.png`
- 暗色页面实拍：`figure-1-verification/docs-what-is-flops-dark.png`
- 图本身亮暗验收：`figure-1-verification/{zh,en}-{light,dark}.png`
- 桌面放大：`figure-1-verification/desktop-detail.png`
- 透明正式图：`../public/docs-img/usage-cross-device{,-en}.{png,svg}`

页面实拍来自已有 `dist/docs/what-is-flops/index.html` 的独立静态副本：删除应用脚本，引用已有 CSS 与当前 `src/pages/Docs.css`，使用最新正式图片。不是线上交互页面截图。视口 1440×1050，图片区宽约 848px，测量见 `docs-measurements.json`。已目视检查亮暗页面截图。

从仓库根目录复现：

```sh
node FlopsWeb/docs-assets/render-command-card.mjs
python FlopsWeb/docs-assets/fill-figure-1.py
PLAYWRIGHT_MODULE=/tmp/flops-system-figure/browser/node_modules/playwright/index.mjs node FlopsWeb/docs-assets/render-figure-1.mjs
PLAYWRIGHT_MODULE=/tmp/flops-system-figure/browser/node_modules/playwright/index.mjs node FlopsWeb/docs-assets/verify-figure-1.mjs
PLAYWRIGHT_MODULE=/tmp/flops-system-figure/browser/node_modules/playwright/index.mjs node FlopsWeb/docs-assets/capture-docs-figure-1.mjs
```

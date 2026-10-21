# 图 1：来源与复现

采用 A：独立 HTML/CSS，Playwright 800 × 500 CSS px、deviceScaleFactor=2，导出 1600 × 1000 PNG。中性底色兼容亮暗主题；中英文各一份。Markdown 使用内嵌同一 PNG 的自适应 SVG：当前文档页未对普通图片设置 max-width，SVG 的百分比宽度避免裁切，不修改页面组件或 CSS。

这是一幅基于真实产品组件结构的静态示意图，不是产品运行截图，不是像素级组件快照，也不是一次真实跨设备任务的记录。展示的是执行尾段与回传结果。设备外壳、排版、顶部流程说明和底部诚实标注属于配图设计，不是产品功能。

## 文案、元素来源（路径相对仓库根目录）

| 画面元素 | 来源与处理 |
| --- | --- |
| CoCoder 名称 | `FlopsWeb/src/content/docs/what-is-flops.md` 的 CoCoder 条目；工作区组件 `FlopsWeb/src/cocoder-ui-core/components/CocoderPane.jsx`。 |
| 文件树、文件标签、关闭符号 | `FlopsWeb/src/cocoder-ui-core/components/CocoderFileTree.jsx`、`CocoderPane.jsx`；样式 `components/cocoder-desktop.css`。按真实树 / 文件视图 / 下方终端结构压缩排版。 |
| `python_core/tests/test_terminal_text.py`、204–206 行代码 | `FlopsDesktop/python_core/tests/test_terminal_text.py`，真实路径和原文。`my-app` 为正文示例项目名；把此真实测试文件放在该示例项目下是示意映射，不代表那个目录实际存在。 |
| `Agent 终端` | `FlopsWeb/src/cocoder-ui-core/lib/cocoderTerminal.js` 的 `AGENT_TERM_NAME`。 |
| 终端右侧竖列、加号 | `FlopsWeb/src/cocoder-ui-core/components/CocoderPane.jsx:1203` 起；`components/cocoder-desktop.css` 的 `cocoder-term-panel` / `cocoder-term-item`。 |
| 终端暗色、等宽字体 | `FlopsWeb/src/cocoder-ui-core/components/CocoderTerminal.jsx` 的 DARK_THEME、Terminal fontFamily；深色卡片背景使用该组件说明的 `#1e1e1e`。为配图适当调整字号。 |
| 终端提示符 | 有意不展示：`FlopsDesktop/python_core/executor/terminal.py` 使用执行端自己的 login shell，产品没有固定 `user@host` / `$` 提示符；没有编造一个产品提示符。 |
| 输出 `collecting ... collected 42 items`、`42 passed in 0.07s` | 本次实际运行 `python -m pytest FlopsDesktop/python_core/tests/test_terminal_text.py -v` 的摘录，完整输出在 `figure-1-verification/terminal-output.txt`。点状进度和 `[100%]` 来自先前同一测试的 `-q` 输出（42 passed in 0.08s）；图中为两种日志格式的排版摘要，不是连续终端原始截图。测试从仓库根目录运行，使用根 conftest 的隔离配置。 |
| 手机用户气泡、透明助手回复、Flops 角色名 | `FlopsMobile/src/screens/ChatScreen.tsx:5796` 起；`FlopsMobile/src/screens/chat/ChatScreen.styles.ts:525` 起的 `userBubble`、`assistantBubble`、`bubbleRole`。图中 85% 用户气泡、14px 圆角依照这些参数。 |
| 手机背景、文字与气泡颜色 | `FlopsMobile/src/theme/appColors.ts`：暗色 `chatScreenBackground: #101010`、`textPrimary: #f3f4f6`、`userBubble: #34343a`、`surface: #1f1f1f`。 |
| 顶栏会话名、返回、更多 | `FlopsMobile/src/screens/ChatScreen.tsx` 的 header / conversationTitle（约 6380 行）；图中会话名取正文项目名 `my-app`。图标用 HTML 字符简化描绘。 |
| `输入消息`、加号、麦克风、发送箭头 | `FlopsMobile/src/screens/ChatScreen.tsx:6813` 起的 renderPlusBtn / renderSendBtn / renderMicBtn，以及 7069 行 placeholder。英文图保留实际中文产品固定文案，未虚构英文版控件。图标为静态简化绘制。 |
| 手机用户请求 | 中英文 `FlopsWeb/src/content/docs{,-en}/what-is-flops.md` 的 `~/Projects/my-app` 段落，缩写为检查项目、运行测试、不提交。属于任务内容，不是产品固定 UI 文案。 |
| 手机完成回复 | 根据本地实际测试结果写出的示例回复：42 项通过，没有提交代码。不是从服务器取得的对话，也不声称已全面审查示例项目或调用 Codex。 |
| 字体 | 终端依照 CocoderTerminal 的字体栈；普通文字使用 Arial / Noto Sans CJK SC 的本机可用替代，不声称 Linux 能还原 iOS 系统字体。 |

## 复现

不增加项目依赖；利用环境已有 Playwright（或指定自己的安装路径）：

```bash
cd FlopsWeb
PLAYWRIGHT_MODULE=/tmp/flops-system-figure/browser/node_modules/playwright/index.mjs node docs-assets/render-figure-1.mjs
npm run build
npm run dev -- --host 127.0.0.1 --port 5187 --strictPort
# 另一个终端：
PLAYWRIGHT_MODULE=/tmp/flops-system-figure/browser/node_modules/playwright/index.mjs node docs-assets/verify-figure-1.mjs
```

输出：`public/docs-img/usage-cross-device{,-en}.{png,svg}`。PNG 为 1600 × 1000；SVG 内嵌同一 PNG，没有外部资源依赖。

## 验证

- `npm run build` 成功（退出码 0），Vite 24.56s；postbuild 成功。完整输出 `figure-1-verification/build.log`。已有源码的重复 onFocus 属性警告、chunk 大小警告均未阻断构建。
- `/docs/what-is-flops`：`figure-1-verification/zh-light.png`、`zh-dark.png`。
- `/en/docs/what-is-flops`：`figure-1-verification/en-light.png`、`en-dark.png`。
- 四张截图均为 1440 × 1100 视口、2x；图片显示宽 848px，与正文相同。完整图及图注在截图中可见；手机任务和测试结果可读，暗色中设备与中性背景分离清楚。
- `checks.json` 保存加载结果、实际主题、显示宽度；SVG 自身的 naturalWidth 是浏览器的默认尺寸，嵌入 PNG 的真实尺寸仍为 1600 × 1000。

## 误认风险

真实产品布局和真实通过数字可能让读者误认为是一次远程执行实录；示例路径也不是测试实际运行路径。因此图片顶部、底部、Markdown alt、图注均标明示意；底部明确输出取自本地测试。应保留完整图，避免裁掉这些说明。没有真实登录用户、设备连接或 Codex 调用的证明，也未声称有。

没有 commit、push 或部署。两篇文档原有的其他工作区修改被保留。

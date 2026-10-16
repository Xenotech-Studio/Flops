# Bug：上传文件按钮失效，仅拖拽可用（网页版 + exe 版）

任务：FlowTask `17d0aef7`。反馈：灵空飞，2026-10-14，经杨皓文转发。

## 结论与最小修复

两端各自的 `src/utils/chatImageAttachments.js` 在 `handleAttachmentSelected` 中保存活的 `input.files`，随即执行 `input.value = ""`。Chromium 同时清空原 FileList，后续 `handleAttachmentFiles` 收到空列表直接返回，既不上传，也不报错。拖拽和粘贴直接把文件交给该函数，不经过 input 重置，所以正常。

修复：在重置 input 前用 `Array.from(event.target.files || [])` 复制文件。保留原有重置行为，允许重复选择同一文件；不修改上传接口、菜单、CSS 或拖拽逻辑。

这不是共享 `flops-chat-ui` 中的 bug。Desktop 和 Web 各改一处 hook；共享子模块无需修改或更新指针。Desktop 修复提交：`99f65dd683f5bb21d804b523f5ace3e5b3412e23`。

## 定位证据

- Desktop 加号菜单位于 `FlopsDesktop/src/components/ComposerAttachWithFlowdoc.jsx`，菜单项当前叫「发送文件」；input 在 `DesktopChatComposerPill.jsx`。
- Web 加号菜单及 input 位于 `FlopsWeb/src/pages/Chat.jsx`，菜单项叫「本地上传…」。
- 两端都调用 DOM input.click()，此入口没有自定义 Electron `showOpenDialog` IPC 分支。
- Chromium 144 / Electron 40.10.6、macOS 的独立复现：FileList 清空前 length=1，清空 input 后同一对象 length=0。
- 集成回归从实际源码提取菜单项及其 handler，挂载实际上传 hook/API，使用 CDP `Input.dispatchMouseEvent` 点击。`elementsFromPoint` 顶层为菜单按钮/其文字，input 存在且 display:none；`Page.fileChooserOpened` 收到 selectMultiple。选择 probe.txt 后，旧代码待传列表为空，本地 HTTP 接收端零请求；两端旧代码都失败。
- 修复后，同样操作出现 ready 附件，本地 HTTP 接收端收到 multipart 文件。每端完整测试收到 8 次上传，浏览器未收集到 error 控制台日志。
- 这证明“文件选择完成后丢失”的根因；不将组件测试中的命中结果解释为完整应用所有布局下均无遮罩。

## 引入历史

- Web：`4b399f906`（2026-05-28），增加拖拽入口、抽取 handleAttachmentFiles 时，把复制 FileList 的时机移到了清空 input 之后。
- Desktop：`e820499c`（2026-06-10），同步 Web 的拖拽/粘贴功能时引入同一错误。
- 当前 Desktop 仓库中 `484ca36` 是 2026-09-23 的 tab hover/右键菜单原生网页遮挡避让；`29c52ed` / `ad1e07f` 是 2026-09-27 的思考占位显示改动。它们没有引入上述错误，不能按任务描述推定为“今天拖拽改动”。

## 验证矩阵

| 项目 | 结果与边界 |
| --- | --- |
| Desktop 开发组件回归 | 通过；真实 React hook、真实 DOM、CDP 鼠标点击、文件选择事件、本地 HTTP 上传 |
| Desktop / Web 生产组件回归 | 均通过，打包后在本地 HTTP 服务中运行 |
| 多选 / 重复同文件 / 图片 / 非图片 / 12 MiB 二进制 | 通过；验证 ready、分类和接收字节数 |
| 取消选择 | CDP 设置空选择，不新增上传；未操作 OS 原生取消按钮 |
| 独立按钮 | 当前主 composer 未发现独立回形针；测试额外按钮调用现有 handlePickAttachments hook |
| 拖拽 / 粘贴 | 真实 DataTransfer / ClipboardEvent 经测试容器进入实际共用上传 hook，通过；未验完整页面的左右拖拽区与 Slate 传播 |
| flops-chat-ui 单测 | 23/23 通过 |
| Desktop 前端生产构建 | webpack production 通过，3 条 bundle 大小/性能警告；未构建或运行 Windows 安装包 |
| Web 完整生产构建 | npm run build 通过，有 chunk 大小警告；vite preview 在 127.0.0.1:18417 启动，完整首页正常加载且无控制台 error |
| pyright strict | 使用 Homebrew Python 后 0 errors / 0 warnings |
| Python 标准全量回归 | 修复前后均在收集阶段出现相同 30 个错误，无新增；本机缺传输密钥配置及 Linux 私钥路径 |
| Python 继续执行可收集测试 | 两次均 727 passed / 14 failed / 32 errors / 4 skipped，46 个失败/错误节点集合完全相同；后端跟踪代码未改动。这是同一后端基线复跑，不声称所有后端用例通过 |
| steward golden | CHECK PASSED |
| server golden | 被已有 FLOPS_TRANSPORT_PRIVATE_KEY_PATH 配置缺失阻断 |

## 仍需验收

1. 完整 Desktop dev 实际聊天页、Windows exe 原生对话框和生产上传服务：当前自动化没有可用原生窗口控制；独立加载 dev URL 只能看到缺 core bridge 的登录页，不能据此声称已在完整 Desktop 复现。
2. Web 完整生产应用聊天页：生产预览已启动，但独立测试上下文没有测试登录态。当前成功的上传是组件隔离测试及本地接收服务，不是登录后完整应用上传到 COS。
3. CI 状态：本机 git SSH 可用，但 gh 未登录，私有 GitHub Actions API 返回 404；需认证后检查推送提交的所有工作流，不能声称 CI 全绿。

## 复跑命令

在 FlopsDesktop 中：

```sh
node scripts/test-chat-file-picker.cjs desktop development
node scripts/test-chat-file-picker.cjs desktop production
node scripts/test-chat-file-picker.cjs web production
node --test src/flops-chat-ui/tests/*.test.mjs
yarn webpack --config config/webpack.config.js --mode production --output-path /tmp/flops-upload-desktop-production
```

在 FlopsWeb 中：

```sh
npm run build -- --outDir /tmp/flops-upload-web-production
npm run preview -- --host 127.0.0.1 --port 18417 --outDir /tmp/flops-upload-web-production
```

每次附件回归输出临时目录，包含 bundle、测试文件和 result.json。原始运行日志保存在本机 `/tmp/flops-picker-*`、`/tmp/flops-upload-*`；临时路径不作为跨机器依赖。

## 可直接粘贴到任务备注

已定位并修复：两端上传选择回调在清空 input 前未复制 FileList，导致用户选中的文件被同步清空，上传静默返回；拖拽绕过此步骤所以正常。两端均改成清空前 Array.from 复制，无共享聊天子模块改动。旧代码两端均复现“选中 1 文件、上传 0 次”；修复后 CDP 点击选择与本地 HTTP 上传通过，覆盖重复选择、取消、多选、图片、12 MiB 非图片及拖拽/粘贴共用链路。两端前端生产构建、23 项共享单测、pyright strict 通过；后端已有失败集合稳定。尚缺 Windows 原生对话框、完整登录后两端上传验收与认证后的 CI 全绿确认，暂不标记全部验收完成。

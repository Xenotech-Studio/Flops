# FlowDoc 富文本文档核心作为 Submodule 的拆分与集成方案

> 目标：将 FlowDoc 前端的富文本文档核心代码抽成可复用 submodule，使 FlopsDesktop、FlopsWeb 等能嵌入「临时打开、编辑 FlowDoc 富文本文档」的能力；可选扩展为包含会议记录等全部文档类型。

---

## 1. 目标与范围

- **核心诉求**：富文本文档相关代码「大量、难重写、高频维护」，希望单一维护点，被多处复用（FlowDoc 自身 + Flops 各前端）。
- **使用方式**：通过 **git submodule** 引入核心仓库，在 FlopsWeb/FlopsDesktop 中作为依赖路径使用（构建时 alias 或直接相对路径）。
- **可选扩展**：若需要「会议记录、网页剪藏等全部文档类型」，可在同一 submodule 中增加对应编辑器壳，并对接同一套抽象接口（见下文）。

---

## 2. FlowDoc 侧：核心边界与外部依赖

### 2.1 建议纳入 Submodule 的核心（富文本引擎）

| 路径 | 说明 |
|------|------|
| `src/editor/markdown.js` | Slate ↔ Markdown 双向转换 |
| `src/editor/__fixtures__/` | 样例 JSON/MD，用于 round-trip 测试 |
| `src/editor/__tests__/markdown.test.js` | Markdown 测试 |
| `src/editor/Editor/` | 全部：constants、contexts、core/*、utils/*、interactions/*、components/* |
| `src/editor/Editor.jsx` | 富文本壳组件（Slate + Yjs + 工具栏 + 事件） |

**不纳入（留在 FlowDoc 或由宿主提供）：**

- `SyncProvider.js`：与 FlowDoc 后端 WebSocket 契约绑定，由宿主创建 Y.Doc 和 provider 后传入编辑器。
- `TranscriptionEditor.jsx`、`WebPageEditor.jsx`、`RemoteBrowserEditor.jsx`：按文档类型的壳，可二期再纳入并做依赖注入。
- 全局/应用级 CSS：核心只保留编辑器本体所需样式（若有独立文件可一并放入核心）。

### 2.2 核心当前对 FlowDoc 的依赖（需抽象为接口）

| 依赖 | 用途 | 抽象方式 |
|------|------|----------|
| `../tree/DocTreeManager.js` | 保存文档标题 | 由宿主通过 `onTitleChange?.(title)` 或 `renderTitle?.(props)` 提供 |
| `../apis/file_to_url.js` → `uploadFileToURL` | 图片上传 | 由宿主传入 `uploadImage?: (file: File) => Promise<string>`，核心只负责调用并插入返回的 URL |
| `../components/EditableTitle.jsx` | 标题输入框 | 由宿主通过 `renderTitle` 或 `title` + `onTitleChange` 提供 |
| `../icons/Icons.jsx` | 块类型图标、拖拽手柄、工具栏图标 | 由宿主传入 `icons` 对象，或核心包内直接依赖 `lucide-react` 并导出默认图标集（宿主可覆盖） |

抽象后，核心包**不**再引用 FlowDoc 的 `tree/`、`apis/`、`components/`、`icons/`，仅依赖：React、Slate 系、Yjs/@slate-yjs/core、以及可选的 lucide-react。

---

## 3. 方案选型：独立核心仓库 vs FlowDoc 整库作 Submodule

### 3.1 方案 A：新建独立仓库 `flowdoc-editor-core`（推荐）

- **做法**：新建仓库，只包含上述「核心」文件，并完成依赖抽象（props 注入 title/upload/icons）；自带 `package.json`（依赖 slate、slate-react、slate-history、yjs、@slate-yjs/core、react、lucide-react 等）。
- **FlowDoc**：`git submodule add <url> src/editor-core`（或 `packages/flowdoc-editor`），现有 `Editor.jsx` 改为薄壳：从 submodule 引入 `RichEditor`，传入 `uploadFileToURL` 适配、`DocTreeManager` 的 onTitleChange、以及 Icons。
- **Flops**：在 FlopsWeb、FlopsDesktop 中各自 `git submodule add <url> <path>`（例如 `FlopsWeb/src/flowdoc-editor`、`FlopsDesktop/src/flowdoc-editor`），在构建中配置 alias（如 `@flowdoc/editor` → 该路径），页面中引入 `RichEditor` 并传入宿主提供的 upload/title/icons 实现。

**优点**：核心单一事实来源、无 FlowDoc 业务代码混入、Flops 只拉取编辑器代码；CI/依赖清晰。  
**缺点**：需要新建仓库与一次抽取 + 抽象开发。

### 3.2 方案 B：FlowDoc 整库作为 Submodule

- **做法**：Flops 将整个 FlowDoc 仓库 add 为 submodule（如 `FlopsWeb/flowdoc`），在 Flops 中仅引用 `flowdoc/src/editor/Editor.jsx` 及 Editor 子目录。
- **问题**：Editor 当前直接依赖 `../tree`、`../apis`、`../components`、`../icons`，在 Flops 构建中这些路径会指向 FlowDoc 仓库内其它目录；若 Flops 不提供这些实现，构建或运行会失败。因此 FlowDoc 仍必须先做「编辑器只依赖注入接口」的重构，然后 Flops 在 submodule 里提供适配层（实现 upload、title、icons）。即便这样，Flops 会拉取整个 FlowDoc（含 tree、userSystem、config 等），体积与认知负担更大。

**结论**：不推荐方案 B；若希望用 submodule 且边界清晰，优先方案 A。

---

## 4. 推荐落地步骤（方案 A）

### 4.1 新建仓库与核心抽取（FlowDoc 侧或独立 repo 维护者）

1. **新建仓库** `flowdoc-editor-core`（或组织内等价名称），结构示例：
   - `package.json`（name 如 `@flowdoc/editor-core` 或 `flowdoc-editor-core`）
   - `src/`：上述核心文件平移过来（`markdown.js`、`Editor.jsx`、`Editor/**`、`__fixtures__`、`__tests__/markdown.test.js`）
2. **依赖抽象**（在核心内完成）：
   - **Icons**：核心内直接依赖 `lucide-react`，实现一套默认块图标 + GripVertical 等；对外 API 支持可选 `icons?: Record<string, React.ComponentType>` 覆盖。
   - **Title**：`RichEditor` 接收 `title?: string`、`onTitleChange?: (title: string) => void`，或 `renderTitle?: (props) => ReactNode`；不引用 EditableTitle。
   - **Image upload**：`uploadImage?: (file: File) => Promise<string>`；核心在需要上传时调用并插入返回 URL。
   - **Sync**：不包含 SyncProvider；由宿主创建 `ydoc`、`provider`（可选），传入 `RichEditor` 的 `ydoc`（必选）、`provider`（可选）、`docId`（可选，用于 cursor 等）。若 Flops 仅「本地临时编辑」可传空 provider，仅用 Y.Doc 本地状态。
3. **对外 API**：
   - 默认导出：`RichEditor`（原 Editor.jsx 重命名亦可）
   - 具名导出：`slateNodesToMarkdown`、`markdownToSlateNodes`（来自 markdown.js）
   - 类型（若上 TypeScript）：Slate 节点类型、RichEditor 的 props 类型

### 4.2 FlowDoc 改为使用 Submodule

1. 在 FlowDoc 仓库中：`git submodule add <flowdoc-editor-core-url> src/editor-core`
2. 将现有 `src/editor/Editor.jsx` 改为薄包装：从 `../editor-core` 引入 `RichEditor`，传入：
   - `uploadImage`：封装 `uploadFileToURL` 为 `(file) => new Promise((res, rej) => uploadFileToURL(file, folder, (err, url) => err ? rej(err) : res(url)))`
   - `title` / `onTitleChange`：从 DocTreeManager 读写
   - `icons`：传入现有 Icons.jsx 的对应导出（或不传用默认）
3. 保留 `SyncProvider.js`、`TranscriptionEditor.jsx` 等在 FlowDoc 内，继续使用 FlowDoc 的 tree/apis/components。

### 4.3 Flops 集成

1. **FlopsWeb**：
   - `git submodule add <flowdoc-editor-core-url> FlopsWeb/src/flowdoc-editor`（或 Flops 根目录下 `shared/flowdoc-editor` 再在 Web 中引用，视是否与 Desktop 共享而定）
   - 在 Vite 中配置 alias：`'@flowdoc/editor': path.resolve(__dirname, 'src/flowdoc-editor/src')`（或指向核心的入口）
   - 新增路由，例如 `/doc/:docId` 或 `/d/:docId`，页面组件中：
     - 创建或从后端拉取 Y.Doc（若需协同则接 Flops/FlowDoc 的 WebSocket provider；若仅本地可 `new Y.Doc()`）
     - 渲染 `<RichEditor ydoc={ydoc} provider={provider} uploadImage={...} onTitleChange={...} />`，其中 `uploadImage`、`onTitleChange` 由 FlopsWeb 的 API 与状态实现。
2. **FlopsDesktop**：
   - 若与 Web 共享 submodule：在 Flops 根目录添加 submodule，FlopsWeb 与 FlopsDesktop 均通过相对路径或 workspace 引用。
   - 否则在 FlopsDesktop 内单独 `git submodule add ... FlopsDesktop/src/flowdoc-editor`。
   - Webpack 配置 alias，同上。
   - 在现有单窗口 React 树中增加「文档」视图/路由（如 hash 或 memory router），渲染 `RichEditor`，同样传入 ydoc、upload、title 等。

### 4.4 依赖与版本

- 核心仓库的 `package.json` 中固定与 FlowDoc 当前一致的 Slate/Yjs 版本，避免多宿主版本冲突。
- Flops 的 FlopsWeb/FlopsDesktop 若将核心以 submodule 源码形式引用，需在各自 `package.json` 中声明与核心一致的 `slate`、`slate-react`、`yjs`、`@slate-yjs/core` 等（peer 或直接依赖），否则可能出现多实例 React/Slate 问题。

---

## 5. 会议记录等「全部文档类型」的扩展（可选）

- **富文本**：上述核心已覆盖。
- **会议记录（TranscriptionEditor）**：依赖 DocTreeManager、EditableTitle、EditableSpeakerTag、ConfirmDialog 等；若纳入同一 submodule，做法为：
  - 在核心包内增加 `TranscriptionEditor.jsx`，对 DocTreeManager、EditableTitle、EditableSpeakerTag、ConfirmDialog 均改为 props 注入（或轻量适配层），由 FlowDoc/Flops 传入具体实现。
  - 或单独目录如 `src/transcription/`，与 `src/editor/` 并列，共享同一 Slate 序列化与块类型。
- **网页剪藏 / RemoteBrowser**：多为 iframe 或只读展示，与 Slate 核心无强耦合，可继续放在 FlowDoc 应用内，或后续再以「可选模块」形式加入同一 submodule 的 `src/webpage/` 等。

建议**一期只做富文本核心**，会议记录等作为二期在同一 submodule 中扩展并统一抽象（title、上传、对话框、说话人标签等均由宿主注入）。

---

## 6. 小结

| 项目 | 建议 |
|------|------|
| 核心边界 | `markdown.js` + `Editor.jsx` + `Editor/**` + `__fixtures__` + markdown 测试 |
| 仓库形式 | 新建独立仓库 `flowdoc-editor-core`，FlowDoc 与 Flops 均通过 submodule 引用 |
| 依赖抽象 | Icons（默认 lucide + 可覆盖）、title/onTitleChange、uploadImage、ydoc/provider 由宿主提供 |
| Flops 集成 | FlopsWeb/FlopsDesktop 增加 submodule 与路由，用 alias 引用核心，按需实现 upload/title 与 Y.Doc 创建 |
| 扩展 | 二期在同一 repo 内增加 TranscriptionEditor 等，统一用 props 注入依赖 |

按此方案，FlowDoc 的富文本文档核心可成为单一维护、多处复用的 submodule，FlopsDesktop/FlopsWeb 即可在应用内嵌入「临时打开、编辑 FlowDoc 富文本文档」的能力；若需会议记录等类型，可在同一 submodule 中扩展并保持同一套宿主接口。

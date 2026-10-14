# FlowBase Applet：React 工程式创作与单 HTML 交付设计

状态：设计提案，未实现。调研日期：2026-10-14。代码基线：Flops `d7489647`。

本文描述后续 React 能力设计；本轮先提交设计，再修复 CSS 丢失、HTML 校验并放宽限额，不引入 React 预设或依赖。体积与 CSS 行为通过本机现有依赖做独立构建实验确认，没有安装包。服务器 FlowDoc 存储端未在本次核查，涉及服务端的事项列为上线前检查项。

## 1. 推荐决策

目标可行，保留现有“源码 map → 构建 → `config.source` → 沙箱 iframe”主链路即可。主要工作集中在构建服务、Agent 接口和校验，不需要把 Applet 改成运行 Vite 的环境。

建议第一版采用：

1. 增加显式 `react-v1` 创作预设。入口由 `entry` 指向 `main.jsx/main.tsx`，系统生成 root 容器与 HTML 外壳；组件、布局全部写 JSX。
2. 平台预置、锁定 React/React DOM 及传递依赖；构建时内联，运行时继续禁网。依赖版本随平台构建预设发版，已有 app 不自动重打包。
3. JSX automatic transform；支持 TS/TSX、普通 CSS import、原生 CSS Modules、文本 SVG 的 data URL import。
4. 一次构建同时收集 JS 和 CSS，生成单份自包含 HTML。禁止运行时外部模块、额外 chunk 和资源文件。
5. 引入可扩展的“预置包及公开 import 路径白名单”，首版只开放 React 所需入口；不开放任意 npm 安装。
6. 先统一将产物上限提高到 2,000,000 字符、sources 总量提高到 4,000,000 字符，并修复 HTML 校验误判；旧 app 保持原产物，不做批量迁移。

体验范围是“Vite React 风格的源码组织与浏览器效果”：不承诺 Vite dev server、HMR、任意插件、package.json scripts、SSR、React Server Components 或任意 npm 工程原样导入。Agent 仍通过 `sources/paths/edits` 操作文件。

## 2. 当前能力与目标差距

以下路径相对仓库根目录，行号是本次调研快照，后续代码变化可能移动。

| 项目 | 当前实现 | 目标所需变化 | 代码依据 |
|---|---|---|---|
| 开发形态 | 单 `source` 或多文件 `sources`；多文件必须有 `index.html` | 新预设允许 JS/TSX 入口，自动生成 HTML | `backend/agent/tools/flowbase/bundler.py:109–134` |
| JSX/TSX | 入口扩展名已接受 `.jsx/.tsx/.ts`；没有 React 依赖与 JSX automatic 预设 | 开启完整 React 构建契约，不只是放行后缀 | `bundler.py:76–77,227–250` |
| 依赖 | 文案禁止 bare import，构建没有预置包 | 固定版本、白名单解析 | `backend/agent/tools/flowbase/tools.py:1364–1376` |
| CSS | HTML 的 `<link>` 会内联；JS 入口只读取一个输出文件 | 收集 JS 对应 `cssBundle` 并内联 | `bundler.py:263–273,326–357` |
| 产物限额 | `len(source) <= 200_000`，按字符，不是 gzip 大小 | 本轮提升至 2,000,000 字符；补充体积诊断 | `tools.py:504–519` |
| HTML 校验 | 全文统计 `<script` / `</script`、`<style` / `</style` 次数 | 按 HTML 解析上下文判断标签，避免 JS 字符串误判 | `tools.py:598–606` |
| 渲染 | `source` 注入 SDK、CSP 后用 iframe srcdoc 执行 | 保持不变，做 React 运行回归 | `FlopsWeb/src/flowdoc-editor-core/flowbase/AppView.jsx:404–437,548–564,1144–1154` |
| 更新 | Agent 文件编辑后重新打包；前端 app_changed 后重建 iframe | 延续；不宣称 HMR 或保留 React state | `tools.py:808–937`；`AppView.jsx:668–675` |

多文件机制在 `b289c04e816abc2844b755037dd48f45faee7cd3`（2026-07-19）引入。当前缺口是 React 工程构建能力，不是重新实现多文件存储。

### 2.1 两个实测的阻塞点

**CSS 丢失：**本机使用 JS 入口导入 `App.module.css` 和 `global.css`，esbuild 返回 `app.js`、`app.css` 两个输出，metafile 中 JS 输出带 `cssBundle`。当前 `_run_esbuild()` 只返回 outfile 的文本，不能把伴随 CSS 交给 HTML 组装器；清理逻辑也只删除 JS outfile 与 metafile，未覆盖伴随 CSS 文件。

**合法 React 被误判为坏 HTML：**最小 React 19.2.0 bundle 包进 `<script>` 后，现有计数规则得到 script 开标签 2 次、闭标签 1 次。多出的 `<script` 来自 React 的 JS 字符串，而非真实 HTML 标签。单纯调大配额仍无法保存该产物。

这些是构建实验与现有函数逻辑的对照，未执行线上保存或浏览器端到端测试。

## 3. 依赖策略

### 3.1 方案比较

| 方案 | 优点 | 代价 / 限制 | 决策 |
|---|---|---|---|
| 固定版本 vendor，构建时内联 | 可离线构建；产物独立；版本可审计；不改 CSP | 每个 app 携带 React；需维护传递依赖和许可 | **推荐** |
| iframe 运行时 CDN | 产物小，接入包方便 | 必须放开 script/network CSP；依赖 CDN 可用性；不再是自包含产物 | **当前模式排除**；未来联网模式须单独定义 |
| 构建时在线拉 npm/CDN | 运行仍可自包含 | 构建不可离线，解析/供应链/版本维护变复杂 | 请求处理阶段排除；只允许受控发版流水线取得固定包 |
| 直接用父页已加载的 React | 表面上能省一份依赖 | opaque origin 下不能读父页对象；ESM 模块也不自动跨 realm 共享 | 不可作为此沙箱方案 |
| 父页持有固定 runtime 源码，组装 srcdoc 时内联 | 可减少数据库中重复保存的依赖字节 | 仍在每个 iframe 解析执行；app 单独导出要补 runtime；三端维护多版本 runtime | 二期可评估，不作首版 |
| external chunk / blob / import map | 可以拆交付内容 | 新资源通道、CSP、生命周期和版本绑定；不满足当前单产物约束 | 不采用 |

`srcdoc` 并不会获得父页模块作用域；省略 `allow-same-origin` 时沙箱是特殊源。保留这一边界，不为共享 React 加回 same-origin。参见 [MDN iframe sandbox](https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Elements/iframe#sandbox)。

React 19 不再提供官方 UMD 构建，因此不能把“复制一个现成 React 19 UMD 文件并读 window.React”当成默认方案；应从固定 npm 包构建。参见 [React 19 upgrade guide：UMD builds removed](https://react.dev/blog/2024/04/25/react-19-upgrade-guide#umd-builds-removed)。

### 3.2 Vendor 与版本契约

建议新增平台自有目录（名称是提案，不是现有文件）：

```text
backend/agent/tools/flowbase/
  react_build.mjs                 # 固定构建入口，不执行 app 提供的脚本
  vendor/react-v1/
    manifest.json                # preset、包版本、esbuild 版本、完整性摘要
    packages/react/…
    packages/react-dom/…
    packages/scheduler/…
    licenses/…
```

从批准的发行包生成可审计依赖闭包；保存 package exports 所需信息、许可和哈希。不能 alias 到 FlopsWeb 的 node_modules：网页自身升级不应改变 Applet 构建；后端部署也不应依赖前端安装目录。

公开允许的 import specifier 建议为：`react`、`react-dom`、`react-dom/client`、`react/jsx-runtime`。`react/jsx-dev-runtime` 留给平台未来调试预设，生产构建不生成它。`scheduler` 作为受信 vendor 内部传递依赖，不对 app 开放。禁止 `react-dom/server`、任意 deep import、Node 内置模块。

`manifest.json` 是平台构建清单，不是允许 app 自行选包的 package.json。版本不接受 `latest` 或 semver 范围。每次新建 app 将服务端解析后的精确版本写进 config；读取和编辑沿用该版本，升级需显式操作。缺失旧版本时明确拒绝重建，不静默升级；已存 HTML 仍可渲染。

本次测量用本机已有 React/React DOM 19.2.0、scheduler 0.27.0；它们是体积基线，**不是对发版时最新版本或安全状态的认定**。正式选版需在实现时审核、锁定、回归。

### 3.3 体积测量与配额

本机工具：esbuild 0.25.12，browser、IIFE、ES2020、automatic JSX、UTF-8；生产构建显式 `process.env.NODE_ENV="production"`、minify、保留 inline legal comments。gzip 使用 Node zlib level 9。

| 实验 | 原始大小 | gzip 大小 | 说明 |
|---|---:|---:|---|
| React + React DOM createRoot + 最小 JSX | 193,949 B（约 189.4 KiB） | 60,531 B（约 59.1 KiB） | 含编译胶水和 Hello 节点，不是两个包压缩包大小之和 |
| useState 按钮 + SVG + CSS Modules + 普通 CSS，JS 输出 | 194,237 B | 60,711 B | CSS 另有 28 B |
| 上述交互示例组装为 HTML 片段 | 194,318 B / 194,318 字符 | 60,770 B | 包括 root/style/script，不含 AppView 注入的 SDK 外壳 |
| 同一交互示例，development 且不 minify，JS 输出 | 1,126,523 B | 187,233 B | 与生产配置对照，不代表线上方案 |

结论：最小 React 已消耗现有 200,000 字符配额约 97%，仅余 5,682 字符。gzip 降低传输大小，但不会降低 `len(config.source)`、数据库解压后内容或 JS 解析成本。

仓库 vendor esbuild 为 Linux ELF，历史引入版本为 0.21.5，本机不能直接执行。因此上表是明确版本的可复现估算，不能当成当前生产 binary 的逐字节结果。新预设须锁定已回归的 esbuild JS API 与配套 binary；旧路径暂不升级。升级编译器也属于构建版本变化。

### 本轮确认：放宽保护阈值，先修复前置问题

用户已确认先处理 CSS 丢失、标签误判和上限调整，React 大版本后续实施。**本轮统一采用最终产物 2,000,000 字符、sources 总量 4,000,000 字符**；继续保留最多 64 文件和现有构建超时。错误信息动态显示当前字符阈值，不混称为字节或 gzip 大小。

选择依据：最小 React 产物约 194K，2M 提供约十倍空间，可容纳业务逻辑、样式与合理的内联资源；4M 的开发源码允许未压缩组件及样式经 tree-shaking/minify 后进入 2M 产物。这里没有人为区分 React 与 vanilla，也不添加额外的 256K 资产硬上限；所有内容受总体保护阈值约束。

**2M 是宽松的极端保护值，不是 iframe 性能保证或浏览器上限。**实际性能由执行复杂度、DOM 数量、图片解码、设备和页栈数量共同决定；2M 文本可正常解析，不代表 2M 任意代码都能流畅运行。当前页栈可同时保留多个 iframe，每个都会有独立 DOM 与 JS 内存。源码长度只能防止误生成超大文档，不能防无限循环或 DOM 爆炸。后续用真实设备与复杂应用采样优化，不再把 194K 这类合法产物挡在门外。本轮未做 2M 产物的真机压力测试，数值不是性能实测结论。

上限也用于避免异常请求在配置存储、代理传输、JSON 序列化、源码/产物多份驻留时成倍放大。FlowBase 工具提示词描述实际配置存储在独立数据库；Redis 是否另有缓存需服务端核实，不将“防 Redis 过大”误写成已确认的 app 存储模型。字符上限延续现有 `len(str)` 契约；UTF-8 字节数可能更大，2M ASCII 约 2 MB，中文通常约 6 MB，应单独观测实际字节量。

未来 React 预设沿用 2M/4M 字符阈值，不另设更紧配额。vendor 不计入用户源码 map，但计入最终产物；gzip 只作传输诊断。多文件 read、create/edit 响应仍应避免把完整大 bundle 放进 Agent 上下文。

服务端 config 校验、请求体、反向代理上限需要部署时核对。本轮放宽的是 Flops 工具侧保护值，不代表已经修改或验证 FlowDoc 服务端限额；也不强迫修改已有 app 数据。

## 4. 开发与存储接口

### 4.1 显式新预设，保持 runtime 为 html

建议 create/edit 新增可选字段：

```ts
build?: {
  preset: "react-v1";
  entry: string;                  // 示例 "src/main.tsx"；必须存在于 sources
}
```

不传 build 继续执行旧规则，仍要求多文件 `index.html`。选择 react-v1 时要求 `sources`，不接受 `source` 与之混用；自动生成外壳，首版不允许同时提交 index.html，避免两个入口权威来源。旧 HTML app 继续可以使用 HTML。

平台保存的 config 示例：

```ts
{
  runtime: "html",
  sdk_version: 1,
  sources: { "src/main.tsx": "…", "src/App.tsx": "…" },
  source: "<div id=\"root\"></div><style>…</style><script>…</script>",
  build: {
    preset: "react-v1",
    entry: "src/main.tsx",
    compiler_version: "<服务端锁定值>",
    dependencies: { react: "<精确版本>", "react-dom": "<精确版本>" },
    vendor_digest: "<平台依赖清单摘要>"
  },
  // platform / tables_declared / permissions / icon / settings 继续保留
}
```

只允许调用方设置 preset/entry，其他构建元数据由平台生成。`sdk_version` 表示数据桥协议，不能用它代替 React 或构建版本。当前 `_normalize_app_config()` 会重建 config 白名单，必须显式保留新 build 元数据，避免一次 edit 丢失预设。

### 4.2 源码示例

```text
src/main.tsx
src/App.tsx
src/App.module.css
src/global.css
src/logo.svg
```

```tsx
// src/main.tsx
import { createRoot } from 'react-dom/client';
import App from './App';
import './global.css';

createRoot(document.getElementById('root')!).render(<App />);
```

```tsx
// src/App.tsx
import { useState } from 'react';
import styles from './App.module.css';
import logo from './logo.svg';

export default function App() {
  const [count, setCount] = useState(0);
  return <button className={styles.card} onClick={() => setCount(count + 1)}>
    <img src={logo} alt="" />点击 {count}
  </button>;
}
```

root 容器由平台保证先于入口脚本出现；无需开发者写 HTML。`createRoot` 是 React 的浏览器客户端挂载接口，参见 [React createRoot](https://react.dev/reference/react-dom/client/createRoot)。

数据仍走 `window.FlowBaseSDK`；React 不获得额外权限。Agent 指导应包含 useEffect 异步请求、错误/加载态、卸载后的结果忽略或取消处理。SDK 写操作只能来自明确业务动作，不应在渲染函数或默认 mount effect 中插入行。生产预设不自动包 StrictMode；若作者自行启用调试模式，要理解 effect 重跑，不将重复副作用误判成数据桥问题。

## 5. esbuild 配置与构建实现

### 5.1 推荐 JS API helper，Python 保留编排

现有 standalone CLI 足以实现 JSX、minify 和 CSS 输出收集，但**CLI alias 本身不是公开 import 白名单，也不是构建沙箱**。如果只给几个 alias，默认解析仍可能接受未批准的 subpath、app 自带 node_modules 或父目录依赖。

推荐新增平台固定的 `react_build.mjs`：Python 使用现有线程子进程方式调用它；helper 通过 esbuild JS API 的 resolver/load 插件只读取批准文件，并用 `write:false` 收集输出。Node 从旧路径的可选语法检查器，变成新 React 预设的必需构建依赖；缺失时拒绝 React 构建，旧路径照常。不运行 app 提供的 vite.config、插件、构建脚本或 package scripts。

esbuild 插件可接管解析和加载，适合实施这种显式虚拟文件/依赖访问策略。参见 [esbuild plugin callbacks](https://esbuild.github.io/plugins/#on-resolve)。

若生产明确要求无 Node，可改为受限临时目录内复制批准依赖闭包后调用 CLI；需要额外的前置解析约束和 OS 文件系统隔离，不能只放宽当前 metafile 的路径检查。此备选不计入推荐方案工期。

### 5.2 构建参数

下面是设计配置，不是可直接上线的完整实现；`restrictedResolver` 必须实现后文边界。

```js
await esbuild.build({
  entryPoints: [entry],
  bundle: true,
  write: false,
  outfile: 'out/app.js',
  metafile: true,
  platform: 'browser',
  format: 'iife',
  target: ['es2020'],
  jsx: 'automatic',
  jsxImportSource: 'react',
  jsxDev: false,
  minify: true,
  treeShaking: true,
  charset: 'utf8',
  define: { 'process.env.NODE_ENV': '"production"' },
  loader: {
    '.js': 'js', '.jsx': 'jsx', '.ts': 'ts', '.tsx': 'tsx',
    '.css': 'css', '.module.css': 'local-css',
    '.svg': 'dataurl', '.json': 'json'
  },
  splitting: false,
  sourcemap: false,
  legalComments: 'inline',
  tsconfigRaw: { compilerOptions: { useDefineForClassFields: true } },
  plugins: [restrictedResolver]
});
```

在自定义 namespace 的 onLoad 中也要按路径设置相应 loader，不能假设文件系统扩展名推断仍自动生效。参数必须由平台控制，禁止 app 的 tsconfig/package.json 覆盖 jsxImportSource、paths、解析条件或生产 define。相同平台预设要生成可重复的相同产物，避免混入临时绝对路径和时间戳。

**JSX：**automatic 避免每个组件为 JSX 额外 import React，固定 import source 为 react。classic 保留给旧路径；新预设不开放任意 JSX runtime。自动转换会引用 `react/jsx-runtime`，必须纳入依赖映射。参见 [esbuild JSX import source](https://esbuild.github.io/api/#jsx-import-source)。

**TypeScript：**`.ts/.tsx` 转译，不做类型检查；不能把“构建成功”等同于类型正确。首版不引入 tsc 到每次保存路径，可提供 SDK、CSS Modules、SVG 的声明示例给本地编辑器。`.js` 保持 JS 语法，含 JSX 的文件用 `.jsx/.tsx`。

**ESM → IIFE：**开发时正常 import/export，交付时无模块请求；关闭 splitting，字面量本地 dynamic import 可由构建器内联，但运行时变量 import、未解析 require 和 top-level await 首版明确不支持。需要初始化异步逻辑时写 async 函数。构建诊断中不能解析的依赖警告应升级为错误，并检查产物无 external imports。

ES2020 是建议最低编译目标，需用实际支持的 Electron、浏览器、iOS WebView 版本验证；它不提供 DOM API polyfill。

### 5.3 CSS 与 CSS Modules

普通 `import './global.css'` 与 `import styles from './App.module.css'` 同时支持。`.module.css` 使用 local-css，普通 `.css` 保持全局语义，不全局开启 local-css。首版不做 Sass、Less、PostCSS 插件、Tailwind 编译，也不声称完整兼容 Vite 的 CSS 扩展。

产物收集过程：

1. 通过 metafile 找到 entry 对应 JS 输出及其 `cssBundle`。
2. 从 `outputFiles` 取 JS/CSS 正文，而不是猜同名 css 或仅读取 outfile。
3. 按一次构建生成的 CSS 顺序内联一个 `<style>`，置于 root/入口脚本之前；不单独逐个构建模块再手工拼接，以免 class 映射或级联顺序不一致。
4. 允许且只消费预期 JS/CSS 输出；未知额外文件导致构建失败。所有输出均在受控工作区或内存中管理，失败也清理。

官方说明 JS 的 CSS import 会生成独立 CSS，需调用方接入；metafile 提供 cssBundle。CSS Modules、dataurl 与 TS loader 为原生能力。参见 [esbuild content types](https://esbuild.github.io/content-types/#import-from-javascript)。这些行为在本次本机实验中已验证。

### 5.4 资产策略：先支持文本 SVG，不偷偷扩大 sources 数据模型

现有 `sources` 仅接受字符串，并以 UTF-8 写文件（`bundler.py:120–127,315–320`）。因此：

- `.svg` 本身是文本，可用 `dataurl` loader；`import logo from './logo.svg'` 得到 URL 字符串，不是 React 组件。首版不支持 SVGR 的 `{ReactComponent}` 或 `?react`。
- CSS `url('./logo.svg')` 同样内联。不要使用 file loader：它会制造 iframe 无法获取的额外资源文件。
- PNG/JPEG/WebP/WOFF2 是二进制，不能把 base64 字符串直接作为 `.png` 文件内容交给 dataurl loader，否则会把 base64 文本再次编码。首版允许源码中已有合法 data URL，不提供二进制文件上传协议。
- 若二期需要文件化二进制资源，另加 `assets: {path: {encoding:'base64', mime, data}}`，先解码、核对 MIME 与字节配额，再设置对应 dataurl loaders；无需放开网络。
- 本地文件需通过 import 或 CSS url 进入依赖图；`<img src="./logo.svg">`、`new URL(..., import.meta.url)`、Vite public 目录与 `?url/?raw` 首版不支持。普通外链图片仍由 CSP 拒绝。
- SVG/字体 data URL 可用现有 `img-src data:`、`font-src data:`。不要宣称新增音视频支持：现有 CSP 未开放 media-src。

### 5.5 解析边界与依赖白名单

建议将文件读取分成 app 与 vendor 两个逻辑 namespace：

- app 的相对 import 归一化后必须命中 `sources` 中的文件，支持目录内 `../`，不允许越出应用根。扩展名补全规则固定为文档约定集合。
- app 的 bare import 只接受完整公开 specifier 白名单；不能用 `startsWith('react')`。例如 `react-dom/server` 不因包名前缀被批准。
- vendor 内部引用只落入 manifest 审核过的依赖闭包；React 和 React DOM 始终解析到同一份 React。
- app 不能定义 vendor 保留路径、node_modules、package.json 或构建配置来覆盖平台包。新的限制只用于 react-v1，不追溯拒绝老源码。
- CSS 的 url/import/composes 同样走受限解析；CSS Modules 的 composes 本地引用按 CSS 语义处理，不能简单用“没 ./ 就是 npm”误拒绝。
- 拒绝 HTTP(S)、协议相对 URL、Node builtin、绝对路径；合法 data URL 只按资产用途放行，不成为执行外部 JS 的通道。
- 在读取前按精确虚拟文件/受信 vendor manifest 授权；不要仅靠打包后检查“没有 ..”。现有 metafile jail 假设所有输入都在 app 目录，简单 alias 到仓库 vendor 会与它冲突，不能直接删除这道检查。
- 最终仍审计所有 inputs 与 outputs、external imports，并清洗错误中的服务器路径。构建在有超时、内存/并发限制的进程中执行；不将 esbuild 本身当 OS 沙箱。

Node helper 接受有界结构化输入，stdout 只返回结构化结果、stderr 放诊断；沿用线程中等待子进程的方式，避免阻塞 Python 事件循环。禁止通过 shell 拼接用户提供的路径或源码。

## 6. 校验、Agent 提示词与可扩展边界

### 6.1 保存校验

保留“全操作成功 → 构建成功 → 校验通过 → 一次保存”的模型，任一失败不写入新 config。

新 React 路径的校验分为：输入结构与配额、依赖解析授权、esbuild 编译、输出闭合检查、最终字符配额、HTML/script 容器检查。构建器缺失或超时必须失败，不能因现有 Node 检查的 fail-open 行为保存未构建的 React 源码。

修复 `_check_html_structure()`：不要在 script/style raw text 中查找伪标签。复用并完善现有 HTMLParser 路径，验证实际容器结束；HTML 本来允许省略的普通闭标签不要过度约束。将 React 字符串 `<script`、JS/CSS 内 `</script>` / `</style>`、大小写与注释等情况加入回归。HTML 内联逃逸需按 JS/CSS 上下文正确实现，不能用粗暴替换破坏 CSS 字符串。已有 `_neutralize_close()` 可作入口，但须验证语义。

生产不内联大 source map；平台可以保存构建诊断或另存受控 map，后续改善错误定位。首版承认 minify 后运行堆栈可读性较差，现有 console 面板仍能显示业务日志与异常。

### 6.2 替换 bare import 禁令

建议给 Agent 的说明：

> React 应用使用 build.preset=react-v1，entry 指向 sources 中的 main.jsx 或 main.tsx。无需 index.html，平台提供 #root。可写 JSX/TSX 组件、普通 CSS import、CSS Modules 和 SVG URL import。预置包入口为 react、react-dom、react-dom/client、react/jsx-runtime；版本由平台锁定。其余 import 必须指向本 app 的源码文件；不可安装 npm 包或从 CDN 加载。数据只经 FlowBaseSDK，写表仍须 tables_declared。TSX 仅转译，不做类型检查。读取/修改 sources，不编辑派生 source。

必须同时更新 `_APP_SOURCES_DESC`、create/read/edit 工具 schema 和 `meta.py`，明确旧 HTML 预设与新 React 预设各自规则，避免“index.html 必须存在”与“main.tsx 入口”冲突。

`flowbase_app_read` 当前已可省略 bundle，只返文件树；沿用并加入 build 元数据。create/edit 当前返回完整 app，React bundle 会使响应很大，建议对 react-v1 默认返回 app 元数据、files_changed、build_stats，不回传派生 source；旧调用返回结构保持兼容。如要提供产物导出，另用明确的产物读取接口，不占日常编辑上下文。

### 6.3 lodash / echarts 怎么回答

使用统一的“预置依赖目录”制度，首版目录里只有 React 基础栈。React 是首批包，不是代码里永远写死的唯一特例。

新增包必须满足：浏览器可运行、不要求网络/Node/额外 worker 资源；许可与依赖闭包可审计；体积、构建时间、运行内存可接受；不依赖放开 CSP；公开入口与版本清晰。通过后以新依赖集版本发版，按使用情况 tree-shake 打入对应 app，不让所有 app 默认携带所有库。

未知 import 返回可操作信息：`包 echarts 未预置；当前支持 […]。可用原生 SVG/Canvas 实现，或申请平台增加预置包。` lodash 类小工具可以写本地模块；不建议 Agent 为绕过白名单粘贴整份压缩库。首次 ECharts 支持可能需要单独的体积与性能预算，不包含在 React 首版工期。

## 7. 文件改动清单

| 文件 / 位置 | 改动性质 |
|---|---|
| `backend/agent/tools/flowbase/bundler.py:109,186,227,303` | 增加 preset 分派；legacy 路径保留；React helper 调用、超时/错误处理、JS/CSS/资产输出收集、构建统计、版本识别；避免单字符串返回无法表达 CSS |
| `backend/agent/tools/flowbase/react_build.mjs`（新增） | esbuild JS API、受限 resolver/load、automatic JSX、CSS Modules、资产内联、单产物约束；不加载 app 插件 |
| `backend/agent/tools/flowbase/vendor/react-v1/`（新增） | 固定包、manifest、许可、完整性校验；构建器 JS API 与平台 binary 配套部署 |
| `backend/agent/tools/flowbase/tools.py:507,598,714,808,1364,1393` | build schema/持久化、入口校验、2M/4M 配额、HTML 校验修复、编辑迁移规则、精简 React 工具返回值、提示词与示例 |
| `backend/agent/tools/flowbase/meta.py:28` | 开发范式、依赖白名单、TS/CSS/资源边界、React SDK 示例 |
| `backend/agent/tools/flowbase/_bundler_test.py` | 保留 vanilla 回归；加入 JSX/TSX、CSS Modules、SVG、依赖/越界、大小、标签误判、原子失败与版本锁定测试 |
| `backend/agent/tools/flowbase/_e2e_test.py` | 在隔离环境增加创建→读取→编辑→真实 iframe 运行的链路验证；禁止向生产写测试数据 |
| `backend/agent/tools/flowbase/client.py:336` | 现有 `{name, config}` 通道理论上可复用；核对是否需要新响应处理，不必新增 React 专用 REST |
| `backend/agent/tools/__init__.py:712` | 原工具名与注册不变；通常无改动 |
| Web/Desktop 的 `src/flowdoc-editor-core/flowbase/AppView.jsx` | **核心渲染无需变化**：继续 source → SDK/CSP → iframe。只需回归 root 执行时机、CSS、RPC、设备信息、刷新；高级调试才需要可选改动 |
| `src/flowdoc-editor-core/flowbase/FlowBaseView.jsx:1003` | 可选 UI 入口：新增“React 应用”模板。现有按钮仍走旧单 source；若要求点击创建即 React，应走可信构建服务，不能前端直接 PUT 未打包 sources |
| FlowDoc 服务端 `/api/base/.../apps` 对应模型/路由（待核实实际文件） | 验证 build 元数据不被剥离、配额和 config 替换语义；必要时调整校验。不能仅凭客户端推断服务端接受 2M 字符及 4M 源码 map |
| 后端部署配置（待定位实际文件） | 新预设需要 Node、配套 esbuild 与 vendor；健康检查、构建并发/内存、版本保留策略 |

Web/Desktop 共享组件若发生实际改动，按仓库规则同步两个 submodule 指针；FlowDoc 独立站版本另行核实。若 source 契约不变，不需要为了 React 复制三套 renderer。

## 8. 向后兼容与迁移

| 已有类型 | 新版本行为 |
|---|---|
| 只有 `source` 的单文件 HTML app | 原样读、改、渲染；不打包、不注入第二份 React |
| `sources` + `index.html` 的 vanilla app，无 build | 走 legacy 打包逻辑；不改变 JSX classic、format 或 minify 等历史行为 |
| 已存 bundle，但当前编译器升级 | 继续渲染已存 source；不自动重建 |
| 新 react-v1 app | 只改 sources，由固定 build 元数据重建 source |

已有 app 不需要迁移。用户主动迁移时，一次 edit 提交 `build` 和完整新 `sources`，移除旧 index.html，成功构建后整体保存；不要自动将任意旧 DOM 操作转换成 React。单文件→React 同样需要完整 sources。

对于 react-v1，编辑 entry、依赖集或编译器版本必须明确变更；仅改 name/icon/settings/tables_declared 不应无故重打包。源码变更仍以旧 build 版本构建。当前工具未暴露 app config 的 revision/CAS；依赖升级不顺带解决该历史问题，上线说明应保留并发编辑最后写入覆盖的风险，若需要版本冲突保护另立小任务。

保留 legacy builder 会产生两条构建路径的维护成本，但能避免为了 React 改动所有历史 app 的 JS/CSS 语义。HTML 标签误判修复作为独立缺陷修复，两条路径都应有回归。

## 9. 验收标准

1. JSX、TSX、多组件相对 import 均可构建；无 index.html，root 正常挂载；点击 useState 按钮更新。
2. 普通 CSS 生效；两个 module.css 的同名 class 不冲突；CSS url 与 SVG import 均无外部请求；最终只有一份 HTML。
3. 生产 bundle 不含开发版本 React，不产生额外 chunk、css、license、map 文件；许可证仍在产物或批准交付清单中保留。
4. 真实 opaque-origin iframe 中无 CDN/资源请求；SDK 查询和声明内写入成功，未声明写入仍拒绝；React 不改变权限。
5. `react-dom/server`、lodash、Node builtin、伪造 react 前缀、CSS import 越界、app 覆盖 vendor、超大资源均明确拒绝，旧 config 不改变。
6. `<script` 在 JS 字符串中不会被误算；真实截断、内联结束标记等有针对性测试。
7. legacy 单文件、多文件 HTML 与历史编辑语义回归通过；新建、按文件读、编辑、迁移、缺失旧依赖版本报错均符合契约。
8. Web/Desktop 与 FlowDoc 的实际前端版本做运行冒烟；若 mobile 平台属于发版范围，增加真机 WebView 测试，而不是只看桌面手机预览框。
9. 在隔离 FlowDoc 存储环境验证接近新限额的 config 可创建/读取/更新；确认代理请求体和服务端限额。按根 conftest 隔离规范执行测试，不使用真实用户数据。

## 10. 工作量估计

估计单位为单工程师有效人天，基于已有 sources/SDK/renderer，不包括完整 Vite IDE、HMR、任意 npm、二进制上传及高级 sourcemap 调试。

| 工作包 | 人天 | 交付 |
|---|---:|---|
| 核对 FlowDoc 服务端契约、部署 Node/限额与固定版本选择 | 0.5–1 | 明确可上线约束及版本清单 |
| Vendor 闭包、manifest、helper 和受限 resolver | 1.5–2 | 固定、离线、可重复的依赖解析 |
| JSX/TSX、CSS Modules、SVG、输出收集与单 HTML 组装 | 2–2.5 | 完整 React 编译链 |
| 工具 schema、build 持久化、版本固定、编辑/迁移与精简返回 | 1–1.5 | Agent 可创建并持续修改 |
| HTML 校验修复、配额、诊断与资源清理 | 1–1.5 | 能保存且失败不破坏旧应用 |
| 提示词、样例、使用说明与构建健康检查 | 0.5–1 | Agent 使用边界明确 |
| 单测、隔离端到端、旧应用回归与三端冒烟 | 2–3 | 可审查的验证记录 |
| 发布接线、固定版本回滚与收尾 | 0.5–1 | 新预设可灰度上线 |
| **合计** | **9.5–13.5，按 10–14 人天安排** | 不含外部等待 |

只跑通 demo 约 2–3 天，但缺乏安全解析、兼容和存储验证，不能视为完成。可选 UI“React 应用”创建入口另加 1–2 天；二进制 assets 协议另加 2–3 天；可用的 source map 调试另加 2–4 天。服务器环境不可用时可先做构建与工具测试，但不能将三端/存储验收标成完成。

## 附录：最小体积实验复现

以下命令使用本机已有 `FlopsWeb/node_modules`，不安装依赖、不写仓库；测量构建输出，不执行 Applet 业务代码。若依赖版本不同，结果会变化。

```sh
node <<'JS'
const path = require('path');
const zlib = require('zlib');
const nm = path.resolve('FlopsWeb/node_modules');
const esbuild = require(path.join(nm, 'esbuild'));
(async () => {
  const result = await esbuild.build({
    stdin: {
      contents: "import {createRoot} from 'react-dom/client';createRoot(document.getElementById('root')).render(<div>Hello</div>);",
      loader: 'jsx', resolveDir: process.cwd()
    },
    bundle: true, write: false, platform: 'browser', format: 'iife',
    target: 'es2020', jsx: 'automatic', minify: true, charset: 'utf8',
    define: { 'process.env.NODE_ENV': '"production"' },
    alias: { react: path.join(nm, 'react'), 'react-dom': path.join(nm, 'react-dom') },
    legalComments: 'inline'
  });
  const js = result.outputFiles[0].text;
  const html = '<div id="root"></div><script>' + js + '</script>';
  console.log({
    react: require(path.join(nm, 'react/package.json')).version,
    reactDom: require(path.join(nm, 'react-dom/package.json')).version,
    esbuild: esbuild.version,
    bytes: Buffer.byteLength(js),
    gzip9: zlib.gzipSync(js, { level: 9 }).length,
    rawOpenScriptCount: html.toLowerCase().split('<script').length - 1,
    rawCloseScriptCount: html.toLowerCase().split('</script').length - 1
  });
})();
JS
```

该实验使用绝对 alias 只为测量可信本地依赖，不代表生产 resolver 的安全实现；生产方案按第 5.5 节执行。

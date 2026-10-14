# FlowBase Applet：React 工程式创作与单 HTML 交付

状态：已实施。实施日期：2026-10-14。

实施提交：

- `a5667353`：vendor React 19.2.0、React DOM 19.2.0、scheduler 0.27.0，包含 MIT 许可与生产文件 SHA-256 清单。
- `c3985b35`：实现 `react-v1` runtime、Agent 接口、构建校验与端到端测试。

前置提交 `91ae4aaf` 已修复 JS import 伴随 CSS 丢失、用 HTMLParser 取代字符串标签计数，并把 HTML 最终产物上限提高到 2,000,000 字符、sources 总量提高到 4,000,000 字符。

## 1. 最终形态

`react-v1` 提供接近普通 Vite React 项目的源码组织方式：组件可拆成 `.jsx`/`.tsx` 文件，可 import 普通 CSS、CSS Modules、SVG 和常见图片。作者只提供源码 map 与固定入口 `main.jsx`，系统生成 HTML 外壳、打包依赖并输出一份自包含 HTML。

运行协议没有改变：前端继续只读取 `config.source`，注入 FlowBaseSDK 后放入 opaque-origin 的 `sandbox=allow-scripts` iframe。没有运行时 CDN、外部 chunk、网络请求或任意 npm 安装。

```text
sources
  main.jsx
  App.jsx
  App.module.css
  global.css
  logo.svg
       │
       ▼
esbuild + vendored React 19.2
       │
       ▼
config.source（HTML + 内联 CSS + 内联 JS/React + data URL assets）
       │
       ▼
AppView iframe srcdoc
```

## 2. Agent 接口

### 2.1 创建

`flowbase_app_create` 和 `flowbase_app_edit` 的 `runtime` 均为枚举：

```ts
runtime?: "html" | "react-v1" // 省略时为 html
```

React app 必须使用 `sources`，不接受单文件 `source`，入口固定为根目录 `main.jsx`。不要求也不读取 `index.html`，外壳由系统生成，`<title>` 使用 app 名称并做 HTML 转义。

```json
{
  "base_id": "base_...",
  "name": "计数器",
  "runtime": "react-v1",
  "sources": {
    "main.jsx": "import {createRoot} from 'react-dom/client'; import App from './App.jsx'; createRoot(document.getElementById('root')).render(<App />);",
    "App.jsx": "import {useState} from 'react'; export default function App(){ const [n,setN]=useState(0); return <button onClick={()=>setN(n+1)}>Count {n}</button>; }"
  }
}
```

### 2.2 读取与编辑

存储结构仍是：

```ts
config: {
  runtime: "react-v1",
  sdk_version: 1,
  sources: Record<string, string>, // 创作源文件
  source: string,                  // 派生的单 HTML 运行产物
  platform: "web" | "mobile",
  permissions: { write: true },
  tables_declared?: string[]
}
```

`flowbase_app_read` 对所有多文件 app 默认只返回文件树，`paths` 读取指定源码。`flowbase_app_edit` 的 `edits` 修改文件后按存储的 runtime 重建；修改 React app 名称也会重建外壳以更新 title。切换 runtime 时，源码必须满足目标 runtime 的入口规则。

## 3. 固定依赖与许可

依赖位于 `backend/agent/tools/flowbase/vendor/react-v1/`：

```text
manifest.json
licenses/
  react-MIT.txt
  react-dom-MIT.txt
  scheduler-MIT.txt
packages/
  react/
  react-dom/
  scheduler/
```

版本固定为 React 19.2.0、React DOM 19.2.0、scheduler 0.27.0。三者均为 MIT。`manifest.json` 记录精确版本、公开 import 和生产文件 SHA-256。依赖升级应增加新的 runtime 版本，而不是静默改变 `react-v1` 的输出。

没有采用 CDN。Applet 的 CSP 封网，而且自包含产物需要离线、可复现地运行。父页已加载的 React 也不能直接跨 opaque-origin iframe 共享模块实例。

公开 bare import 白名单为：

- `react`
- `react/jsx-runtime`
- `react-dom`
- `react-dom/client`

`scheduler` 只供 vendored React DOM 内部解析，不向 app 源码开放。`lodash`、`echarts`、`react-dom/server`、Node 内置模块和任意 deep import 均拒绝；错误会列出可用导入。相对 import 可自由组织 app 内文件。

## 4. 构建配置

React 构建复用现有静态 esbuild 二进制与输出收集链路，关键参数为：

```text
--bundle
--platform=browser
--format=iife
--target=es2020
--minify
--jsx=automatic
--jsx-import-source=react
--define:process.env.NODE_ENV="production"
```

`react`、`react-dom` 和内部 `scheduler` alias 到仓库 vendor 目录。构建 metafile 只允许 app 临时目录和固定 vendor 根目录中的输入，继续拦截越界文件访问。

loader 配置：

| 源码 | 行为 |
|---|---|
| `.js/.mjs/.jsx/.ts/.tsx` | esbuild 转译、tree shaking、打成单 IIFE |
| `.css` | esbuild CSS bundle，收集后注入生成 HTML 的 `<head><style>` |
| `.module.css` | esbuild 原生 local-css/CSS Modules 行为 |
| `.svg` | data URL |
| `.png/.jpg/.jpeg/.gif/.webp` | data URL |

CSS 与 vanilla 多文件 app 共用 `_insert_css()`；没有独立 CSS 文件遗留。生成 HTML 为：

```html
<!doctype html>
<html>
  <head><meta charset="utf-8"><title>...</title><style>...</style></head>
  <body><div id="root"></div><script>...</script></body>
</html>
```

用户 HTML 的标签配平只在 `html` runtime 的 `index.html` 上检查。React 外壳由系统生成，最终产物仍经过 HTMLParser 和内联 JS 语法校验；React bundle 中字符串或注释里的 `<script` 不会被当成标签。

## 5. 限额

| 对象 | 上限 | 目的 |
|---|---:|---|
| `html` 最终产物 | 2,000,000 字符 | 极端保护，不限制合法的大型 vanilla app |
| `react-v1` 最终产物 | 800,000 字符 | 覆盖约 194K 的最小 React 19.2 产物并保留约 4 倍业务空间 |
| 所有 runtime 的 sources 总量 | 4,000,000 字符 | 容纳未压缩组件、样式和内联资源 |
| 文件数 | 64 | 防止异常生成 |
| 单次构建 | 20 秒 | 防止构建占用失控 |

上限按 Python 字符数计算，不是 gzip 大小。React 依赖计入最终产物，不计入作者 sources。800K 是存储、序列化和 iframe 解析的保护值；浏览器能接受更大的文本不等于任意大代码都能流畅运行。

## 6. 前端与三端集成

AppView 不需要 runtime 分支。Web 与 Desktop 使用共享的 `flowdoc-editor-core/flowbase/AppView.jsx`，读取 `config.source` 并构造 iframe `srcdoc`；FlowDoc 独立站消费同一运行产物协议。`runtime` 是后端创作与重建元数据，不需要透传到 iframe。

现有 SDK、安全区变量、移动端预览、CSP、sandbox 和 app_changed 刷新行为全部保持不变。React app 没有额外数据权限，仍只能使用父页注入的 `window.FlowBaseSDK`。

## 7. 兼容性

- 省略 runtime 的旧 create/edit 调用继续按 `html` 处理。
- 既有单文件 HTML app 不迁移、不重建。
- 既有带 `index.html` 的多文件 vanilla app 继续走原构建路径。
- 已存 React app 的运行只依赖派生 `config.source`；即使构建服务暂时不可用，已存产物仍可渲染。
- React app 编辑必须保留 `main.jsx`，未知 runtime 会明确拒绝，不会静默回退。

## 8. 验证

自动测试覆盖：

- `main.jsx + Button.jsx + global.css + Button.module.css + logo.svg` 构建为自包含 HTML。
- CSS 注入、SVG data URL、React 代码内联、HTML title 转义和 800K 预算。
- create、文件级 edit、缺入口、`lodash` 拒绝及白名单错误信息。
- 生成的 React bundle 通过 HTMLParser/JS 保存校验。
- 真实 React 19.2 `useState` 计数器经 create → bundle → `sandbox=allow-scripts` iframe，在 Playwright Chromium 中完成挂载和点击更新；CSS Modules 生效且无网络请求。
- 同时用仓库生产版本 esbuild 0.21.5 验证构建参数兼容。

相关实现：

- `backend/agent/tools/flowbase/bundler.py`
- `backend/agent/tools/flowbase/tools.py`
- `backend/agent/tools/flowbase/meta.py`
- `backend/agent/tools/flowbase/_bundler_test.py`
- `backend/agent/tools/flowbase/vendor/react-v1/manifest.json`

## 9. 已知边界

`react-v1` 提供的是 Vite 风格的源码体验，不包含 Vite dev server、HMR、任意插件、package.json scripts、SSR、React Server Components 或任意 npm 项目直接导入。TypeScript/TSX 只转译，不做完整类型检查。更新 app 会重建 iframe，React state 不保留。

增加新的通用库应通过新的、版本化 runtime 预设和明确白名单完成，并同步 vendor、许可、哈希、体积预算与浏览器回归；不要把当前 resolver 放宽为任意 bare import。

# 浏览器行为测试页

正式地址：`https://flops.xenotech.studio/_dev/browser-test`（末尾带 `/` 或
`/index.html` 也可）。没有菜单、首页或站点地图入口。

源码是 `FlopsWeb/public/_dev/browser-test/index.html`，单个中文 HTML 文件，
CSS 和 JavaScript 内联，零外部依赖。Vite 的现有 `public` 复制机制会在正常
`npm run build` 时把它放入 `FlopsWeb/dist/_dev/browser-test/index.html`；
正式 nginx 的现有静态文件规则直接提供它，不经过 Python API，也不新增服务。
在有其他 Web 改动的共享工作区，可只复制这个文件到相同的 `dist` 子路径，
无需构建整个工作区、修改 nginx 或重启任何服务。HTML、`.mjs` 测试和本文档
不匹配当前 uvicorn 默认的 `*.py` reload 监控规则。

隐藏路径不是鉴权机制。本页沿用站点已有静态页面的访问策略，不另造凭证，
也不读取登录状态、业务数据或存储。输入内容与日志只留在当前文档内存中；
请使用测试文本。页面不请求权限、摄像头或剪贴板。

点击按钮可手动测试原生 `window.alert`、`window.confirm`、`window.prompt`，
结果区和 UTC 时间日志区分 `undefined`、`true/false`、`null`、空字符串与普通
字符串。独立的自绘 HTML modal 用来区分网页 DOM 和原生 JS dialog；另有
单行输入、textarea、select、checkbox、普通同页跳转、新标签、页内锚点与刷新。
链接只指向本测试页，刷新恢复初始状态，加载时不会弹窗。

静默测试（在仓库根目录执行）：

```sh
node --test FlopsWeb/scripts/browser-test.test.mjs
FLOPS_BROWSER_TEST_ORIGIN=https://flops.xenotech.studio node --test FlopsWeb/scripts/browser-test.test.mjs
```

第一条检查页面内容与回调逻辑，原生 dialog 使用内存替身，不打开浏览器或弹窗。
第二条额外对现有正式服务做只读 GET，验证隐藏路径与导航目标返回 200 和正确
HTML，并验证首页、登录页及公开兼容性 API；它不启动测试服务器。
HTTP 检查要求当前 `dist` 和静态测试页源码对应同一次发布。

# 浏览器行为测试页

正式地址：`https://flops.xenotech.studio/_dev/browser-test`（末尾带 `/` 或
`/index.html` 也可）。没有菜单、首页或站点地图入口。

源码位于 `FlopsWeb/public/_dev/browser-test/`，`index.html` 是测试页，
`target.html` 是独立跳转目标。两页均采用内联样式，零外部依赖。Vite 的现有
`public` 复制机制会在正常 `npm run build` 时将两页复制到 `FlopsWeb/dist/_dev/browser-test/`；
正式 nginx 直接提供这些静态文件。`/_dev/browser-test/` 下的缺失文件返回 404，
与站点其他路径的 SPA 回退规则分开。
在有其他 Web 改动的共享工作区，可只复制这两个文件到相同的 `dist` 子路径，
无需构建整个工作区、修改 nginx 或重启任何服务。HTML、`.mjs` 测试和本文档
不匹配当前 uvicorn 默认的 `*.py` reload 监控规则。

隐藏路径不是鉴权机制。本页沿用站点已有静态页面的访问策略，不另造凭证，
也不读取登录状态、业务数据或存储。输入内容与日志只留在当前文档内存中；
请使用测试文本。页面不请求权限、摄像头或剪贴板。

点击按钮可手动测试原生 `window.alert`、`window.confirm`、`window.prompt`，
结果区和 UTC 时间日志区分 `undefined`、`true/false`、`null`、空字符串与普通
字符串。独立的自绘 HTML modal 用来区分网页 DOM 和原生 JS dialog；另有
单行输入、textarea、select、checkbox、普通同页跳转、新标签、页内锚点与刷新。
当前标签及前台、后台新标签入口均通往同站的「跳转目标页」。前台可直接点击，
后台可用中键或 Ctrl（macOS 为 ⌘）点击。刷新恢复初始状态，加载时不会弹窗。

独立的浏览器 Console 区域可分别输出 `console.log`、`console.warn`、`console.error`，
也可一键输出三种。每条消息只包含固定前缀 `[FLOPS_BROWSER_CONSOLE_TEST]`、日志
级别与点击时的 UTC 时间，便于 Agent 读取核对；它不读取表单、凭据、Cookie 或
其他页面数据，也不执行用户提供的脚本。

在测试对话中用支持新版回执的 CoBrowser 打开原页面，找到「等待任务自动测试器」。
默认选中「前端模式」。时长默认 100 秒，可改为 1 至 100 秒。点击「开始测试」并确认登记，留在页面观察倒计时和自动续租。
倒计时结束或点击「提前结束」后，页面发送完成回执。登记显示「报表已进入队列」，
完成显示「演示报表已生成」并附同源跳转目标。结果和失败原因记录在本页 UTC 时间日志中。

配色通过 CSS `prefers-color-scheme` 即时跟随浏览器亮暗模式，声明
`color-scheme: light dark` 以适配表单及原生控件。没有手动主题开关，
不读取 Flops 偏好或浏览器存储；切换主题不重载页面，不影响输入和结果日志。

静默测试（在仓库根目录执行）：

```sh
node --test FlopsWeb/scripts/browser-test.test.mjs
FLOPS_BROWSER_TEST_ORIGIN=https://flops.xenotech.studio node --test FlopsWeb/scripts/browser-test.test.mjs
```

第一条检查页面内容与回调逻辑，原生 dialog 使用内存替身，不打开浏览器或弹窗。
第二条额外对现有正式服务做只读 GET，验证隐藏路径与导航目标返回 200 和正确
HTML、已移除的独立回执页返回 404，并验证首页、登录页及公开兼容性 API；它不启动测试服务器。
HTTP 检查要求当前 `dist` 和静态测试页源码对应同一次发布。

可选的真实亮暗渲染回归使用已有 Playwright/Chromium，默认打开本地真源；设置
`FLOPS_BROWSER_TEST_ORIGIN` 后检查线上真实页面。以下复用服务器已有 Python
Playwright 随附的 Node 模块，不安装依赖，不创建 `.py` 文件或触发服务 reload：

```sh
FLOPS_BROWSER_TEST_PLAYWRIGHT="$(python -c 'from pathlib import Path; import playwright; print((Path(playwright.__file__).parent / "driver/package/index.mjs").as_uri())')" \
FLOPS_BROWSER_TEST_ORIGIN=https://flops.xenotech.studio \
FLOPS_BROWSER_TEST_SCREENSHOTS=/tmp/flops-browser-test-theme \
node --test FlopsWeb/scripts/browser-test.test.mjs
```

该用例仅启动独立无头 Chromium，检查亮/暗首次加载、同一文档即时切换、表单值
和结果保留、按钮悬停、日志和 HTML modal。实际计算文字对比度 ≥ 4.5、表单边框
对比度 ≥ 3，并输出两种模式的页面/modal 截图。不会点击标准 JS dialog 按钮；
任何原生弹窗或页面脚本错误都会使测试失败。未提供 Playwright 模块时明确跳过
此用例。可用 `FLOPS_BROWSER_TEST_CHROMIUM` 指定已有 Chromium 可执行文件。

## 后端托管演示

用 CoBrowser 在测试对话打开 [等待测试器](https://flops.xenotech.studio/_dev/browser-test/#wait-test)。
在同一测试区选择「后端模式」后点击「开始测试」，在可信确认卡核对本次授权。页面显示「已登记」后可关页或退出
Desktop。100 秒后重新进入原对话，核对登记回执和成功回执。也可在原对话的登记回执中撤销，
验证站点停止续租。支持恢复的 CoBrowser 会自动显示当前对话仍在运行的任务。点击
「提前结束」时，Flops 记录请求，站点后台按正常完成流程回报。后端模式仍固定 100 秒。

登记文案通过 CoBrowser 的回执扩展授权，完成时站点后台按自然完成或提前结束动态生成标题、摘要、Agent 文案与同源链接。
明文对话走公开 `notification` 字段；加密对话或绑定加密 Agent 时，站点后台从 `register` 取得一次性 `notification_seal` 公钥（并用交接时页面传来的 `sealPubkey` 核对防降级），通过 RFC 9180 HPKE Base Mode 密封后经 `notification_sealed` 上报，测试站点不接触任何会话或 Agent 私钥。

服务独立部署在 [browser-wait-demo](../../scripts/deploy/browser-wait-demo/)。任务交接入口是
`POST /_dev/browser-test/backend-wait`，接受 JSON 中的单次认领码（及可选的 `sealPubkey`）。浏览器请求必须同源，
不发送登录 Cookie。来源和 Fetch Metadata 约束网页跨站请求，任务权限由 Flops 验证认领码。
公开兑换契约不提供按目标站点校验签发来源的选项，认领码是持有者凭据。服务仅访问部署时固定的
Flops HTTPS 来源，禁止跳转，无任意 URL、会话选择、用户令牌、数据库或内部 Flops API。
Nginx 限制每个来源 IP 的请求速率、总速率、并发和请求大小，站点最多同时运行四个演示。
认领码、登记 secret 和等待 token 只在内存使用。交接成功回执仅含站点时钟、实例启动时间和本次任务的预计结束时间。

站点收到 Flops 登记成功后返回 202。运行中的重复交接复用已有工作，Flops 拒绝登记过的认领码。
登记与完成的短暂网络失败会用相同请求重试一次。若页面未收到确认，原对话中的回执可用来核实。
站点进程重启会丢失所有正在运行的演示，停止续租后 Flops 按租约到期处理。已经被 Flops 接受
的完成由正常回执链路投递。

部署时将 `service.py` 安装为 root 所有的 `/opt/flops-browser-wait-demo/service.py`，
将 systemd 单元安装到 `/etc/systemd/system/`，执行 `systemctl daemon-reload` 后启用并
启动它。单元使用独立动态用户，只监听 `127.0.0.1:18477`。将 `nginx-rate.conf` 加入 Nginx
的 HTTP 级 `conf.d`，在现役 Flops HTTPS server 块 include `nginx-location.conf`。
核验 `nginx -t` 后平滑重载 Nginx，再原子替换浏览器测试页的 `dist` 静态文件。
回滚先恢复旧测试页并移除 HTTPS include 和限流配置，配置检查通过后平滑重载，再停用测试单元。
Flops Server 和 Desktop/Core 的生命周期保持独立。

### 刷新和恢复

CoBrowser 主进程从当前呈现窗口和顶层文档取得对话和来源，再带既有 Bearer 调用
Flops 的站点控制接口。网页既不传对话 ID，也不读取 Flops 登录 Cookie。旧版 CoBrowser
可以开始后端测试，新版提供当前对话的自动恢复和提前结束。交接后页面可立即显示站点提供的预计时间。刷新后的恢复和提前结束由可信桥查询当前对话。前端模式仍由网页报告完成。

站点在认领时明确允许提前结束。Flops 校验归属、来源、模式、撤销和租约，以幂等方式记录
用户请求。站点用任务自己的等待凭据查询请求并调用既有完成接口。状态以 Flops 回执为准，
站点进程启动时间仅用来识别已丢失的运行状态。界面展示预计剩余时间和实际结果，多任务
各有单独的提前结束按钮。Web Storage 仅存模式偏好。

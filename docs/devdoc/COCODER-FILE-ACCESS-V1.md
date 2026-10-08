# Cocoder 文件访问 v1 契约（第二、三阶段实施依据）

状态：第二阶段主链和第三阶段有界分段浏览已实现；第三阶段的无索引随机位置真实行号、可靠追加链仍有明确限制，见末节。core 0.2.35 提供范围通道，0.2.36 增加 64MiB 写入上限协商。

## 当前状态与迁移

- `tool_snapshot`：工具本次返回的证据快照；不是当前文件。复制、下载只导出快照。
- `compat_preview`：现有 Cocoder 摘要接口，没有新能力的执行端走此路径。即使 truncated=false，也不升级为完整文件：旧接口可能忽略非法 UTF-8 字节，且没有稳定版本契约。
- `complete_file`：新协议成功完成后使用。仅在同一版本的全部原始字节接收成功、解码成功、长度校验及终止帧校验通过后进入。收到部分字节或新能力位本身不足以进入此状态。
- 新协议的 `range_preview` 是分段只读状态，不能标为完整文件。
- 未识别的能力、离线执行端、旧服务端响应都不能乐观升级状态。旧摘要路径继续工作，不通过 shell 模拟新协议。
- 旧摘要读取和媒体上传保持不变。正文中的历史截断标记原样保留；无法由旧响应确定的省略数量、原始行号不得推算。

## 能力与权限

能力名：`executor.files.read_stream.v1`。仅实现全部下述读取、身份、取消、末尾和续读语义的执行端才能声明。

能力声明是协议协商，不是权限授予。每个请求仍校验用户、执行端归属、路径权限及当前连接；不得仅凭缓存键或 request_id 授权。Agent 与 UI 使用同一文件访问服务，模型输出预算在工具适配层应用。能力不包含写入授权。

## HTTP 表示与范围

端点：HEAD / GET / PUT `/api/cocoder/file_stream?device_id=…&path=…`，复用现有 Bearer 鉴权和执行端归属/工作区权限。PUT 另校验写能力。

完成凭证：GET `/api/cocoder/file_stream/result/{request_id}`。仅同一用户可访问，60 秒有效、进程内最多 1024 项，不包含正文；客户端完整状态需同时校验此凭证。服务端响应 X-File-Request-Id，调用方不能指定请求 ID。

- 文件内容响应为原始字节，Content-Encoding 为 identity，不能先解码、插入提示或截短行。Content-Type 可携带探测结果但不替代字节完整性。
- HEAD 返回当前文件元数据、Content-Length、弱 ETag、Accept-Ranges: bytes，不扫描全文计数行。
- GET 无 Range：200，当前有限版本的完整字节流。
- GET Range: bytes=start-end（两端包含）、bytes=start-、bytes=-suffixLength：206，Content-Range: bytes start-end/size，Content-Length 为实际选中长度。末尾读取直接支持 suffix range。
- 范围必须按 RFC 9110 校验；首版仅支持一个范围，多范围明确拒绝，不静默拼接；合法但不可满足的单范围返回 416 和 Content-Range: bytes */size。
- 空文件无范围 GET 返回 200、长度 0；任意不可满足范围返回 416。
- 元数据 ETag 明确为弱值 `W/"version"`。续读携带 `X-File-Version`，不匹配 412；不将弱值用于强 If-Match。v1 对 If-Match/If-Range 请求返回 400，禁止静默忽略这些条件。
- version 为连接会话随机 ID + dev/inode/size/mtime_ns/ctime_ns 的不透明摘要，只提供尽力变更检测，不证明原始内容一致。每次范围读结束检查已打开对象及当前路径的 stamp；不先扫描全文生成强标签。
- 读取过程中计算选中范围 SHA-256，结束帧和完成凭证携带 sha256；全文读取完成时才具有整文件内容摘要。保存必须同时带 X-File-Version 和 X-File-Sha256；执行端保存前重新流式计算原文摘要、检查文件 stamp，匹配才替换。未改字节不替换文件。
- 原契约的“无扫描元数据具有强 ETag”不可由通用可变文件系统可靠实现，已撤回。弱版本检测仍存在非配合外部进程在极小检查窗口写入的竞态；不宣称快照隔离或原子 compare-and-swap。对无法证明的追加不复用前缀。
- 总行数、任意窗口的全局行号不是 v1 必填字段；未知为 null，不以展示行号替代原始行号。超长行跨块时字节连续，UI 可标记行片段，不能插入伪造换行后允许保存。

## 文件身份与元数据

元数据结构（字段名规范）：

```
executor_id: string
executor_session_id: string  # core 重启/重连导致身份命名空间变化时更换
file_id: string              # 不透明，当前会话内底层文件对象身份；路径不等于身份
canonical_path: string
version: string              # 不透明弱版本；不是内容哈希，客户端不得解析
size_bytes: integer >= 0
max_edit_bytes: integer      # 0.2.36 为 67108864；缺失按 16777216
mtime_ns: string             # 十进制字符串，避免 JS 精度损失；仅用于提示/探测
change_kind: unchanged | append | reset | unknown
previous_version: string | null
verified_prefix_bytes: integer | null
```

缓存键至少包含 executor_id、executor_session_id、file_id、version、字节范围。canonical_path 是授权和显示信息，不代替文件身份。mtime_ns、size_bytes、头部 hash 单独或组合都不能证明内容未变。

## 读取生命周期与转发

一次逻辑读取对应唯一 request_id，禁止每个数据块创建独立工具任务。执行端打开文件后发送 metadata，再发送连续字节块，最后发送 end；失败发送 error。服务端边收边转，不聚合全文 JSON，不走 COS。

内部元数据至少包括 request_id、file_id、version、选中区间 start/end_exclusive、snapshot_size。数据块携带 request_id、sequence、absolute_offset 和 base64 data。为复用现有 JSON WebSocket 接收循环，v1 的 WS 段使用 base64（约 1/3 带宽开销）；HTTP 段还原原始二进制，不混入提示。未修改框架的工具结果协议或 outbox。结束帧带 request_id、bytes_sent、version、complete=true。区间采用半开表示，HTTP 层负责与包含式端点转换。

接收方校验 offset 连续、序号、长度和终止帧，缺块/重叠/重复/提前断连均不能认定完整。HTTP 头发出后的版本失效必须中断响应，不能插入 JSON 错误污染正文；客户端丢弃未完成版本。鉴权、文件不存在、权限不足、版本冲突在响应头之前分别使用 401/403/404/412；执行端断连为可重试的传输失败。

分块固定 256KiB；初始 4 个额度，HTTP 消费一个块后归还一个额度；每连接 core 最多 4 个活跃传输、服务端每用户最多 4 个。服务端队列容量 6（含元数据和终态），溢出失败，不阻塞共用 WS 接收循环。单请求正文及编码缓冲目标小于 4MiB。最后一个正文块暂留到终态和 SHA-256 校验成功后才交给 HTTP，防止未验证的流看起来已经传完。30 秒无额度/上传数据超时回收。

PUT 同一 request_id 下逐块写临时文件，每块 ACK 后才传下一块；0.2.36 为 64MiB 上限，旧 core 缺失 max_edit_bytes 时仍按 16MiB，flush/fsync 后检查原文件并替换，异常清理临时文件。保留 mode；不承诺保留所有平台扩展属性。

客户端 AbortSignal/连接断开 → 服务端取消 request_id → 执行端停止读盘并关闭句柄。取消幂等；结束与取消竞争时只接受一个终态。断连必须有资源超时回收；取消目标 1 秒内停止持续工作，允许在途数据到达。

## 末尾、追加与轮转（第三阶段必需）

每次读取都针对有限 snapshot_size，不能把不断增长文件作为永不结束的全文 GET。

1. 到末尾使用 suffix range，返回该版本的绝对字节范围，不先扫描总行数。
2. 跟随使用有界请求循环：记录 file_id、version、已消费的 end_exclusive，然后探测后续版本。
3. 仅执行端能证明新版本完整保留旧前缀时，change_kind=append，previous_version 指向旧版本，verified_prefix_bytes 覆盖已消费部分；客户端才可复用旧缓存并读取新增范围。
4. 同大小修改、缩短、轮转替换、身份变化、无法证明仅追加：reset/unknown，旧缓存失效；提示文件已变化并重新取末尾，不拼接两个版本。
5. 部分 UTF-8 字符和末尾未结束行在相同追加链内保留增量解码状态；reset 清空该状态。
6. v1 当前只返回 change_kind=unknown、previous_version=null、verified_prefix_bytes=null。每次变化均保守失效，不推断仅追加；第三阶段 UI 可重新取末尾。若将来加入可靠前缀证明，仍使用当前字段，无需再定义协议。

## UI 边界与写入前置条件

目标策略：<=16MiB 自动完整加载；16–64MiB 默认分段只读、显式加载全文编辑；>64MiB 分段只读。现已启用三档；16–64MiB 的全文编辑入口仅在执行端 max_edit_bytes 允许时开放。旧范围 core 可浏览大文件，但需升级到 0.2.36 才能保存超过 16MiB 的文件。

完整解码失败不允许忽略非法字节后保存。范围预览永远不能作为完整文件提交。第二阶段写入必须携带加载版本并检测外部改动，安全完成文件替换；不得把新读取能力当作已经具备原子并发写入能力。对不配合的外部写进程不宣称事务保证。

## 验收矩阵

覆盖空文件、CRLF、跨块 UTF-8、单行 120K 字符、5.86MB COLMAP、1GiB 日志、尾部无换行、追加、同大小改写、截短、轮转、core 重启、慢消费者、取消、断连、越权、412/416、旧能力回退。Desktop/Web 相同状态、正文与阈值；Agent 读取 500KB 之外范围无缺口或重复。

规范参考：https://www.rfc-editor.org/rfc/rfc9110 （Range、Content-Range、ETag、If-Match）。本契约不修改 COLMAP 或其他原生文件格式。

## 本阶段校验与部署

- 新 core / CLI 需发版（core 0.2.35）；先部署兼容服务端，再更新双端共享 UI，最后逐台升级 core。旧 core 501、旧服务端路由 404 均保留兼容摘要回退；已进入新通道后的校验/解码失败不回退为可编辑摘要。
- UTF-8 使用 fatal 增量解码；保留 BOM 与 CRLF，未修改不触发写入。>8MiB、>100000 行或单行 >20000 字符以纯文本配置构建 CodeMirror，关语言解析、语法缩进、括号匹配及自动换行。
- 端到端集成覆盖原字节、跨块 UTF-8、尾部范围、412/416、同用户完成凭证、保存冲突、慢消费者、断连取消。1GiB 稀疏文件慢读测试验证仅四块在途，联合 bridge/core 的 Python 分配峰值小于 4MiB；这不是浏览器或生产代理的实测。
- ASGI 响应层必须在取消时清理（不能只依赖 async generator finally）；发送取消的清理过程屏蔽取消作用域，最多等待 0.5 秒。已在途 socket 写入不承诺被撤回，取消阻止后续读盘和块发送。
- 生产反向代理需尊重 X-Accel-Buffering: no，保持流式响应；完成凭证与执行端 WS 必须路由到同一服务进程（当前 WS 注册表本身即为进程内）。多 worker 粘性路由及真实 WAN P95 尚需部署验证。
- 分段浏览客户端 128MiB 指标、Windows 实机替换行为、真实慢盘阻塞 syscall 下 1 秒取消及真实网络时延，尚未验收。本阶段不宣称所有平台硬实时取消。


## 第三阶段实现与协议修订（2026-09-21）

### 已交付

- 双端使用同一 `CocoderRangeView` / `cocoderFileRanges`。每段正文 512KiB，左侧额外 1 字节用于识别行片段，右侧最多 3 字节用于 UTF-8 边界；不为分段浏览扫描前文或全文计数。跨段字符完整显示，不重复；非法 UTF-8 在只读预览中明确标记替代字符，全文编辑仍 fatal 解码。
- 上一段、下一段、跳末尾、滚轮/滚动条/键盘到达边界读取，保留当前片段直到新片段校验完成。区段之外显示未加载提示，位置用半开字节区间。只对视口行创建 DOM；关闭/隐藏/离线中止活跃请求。
- 缓存按服务器、登录凭证、执行端、路径、会话、file_id、version、实际范围键控，全局 LRU 正文最多 `2MiB + 24B`，通常 4 项；行锚点只保留最多 256 个标量，不保存累计正文。版本变化先淘汰旧缓存及锚点。每次导航先 HEAD，不能仅依据路径命中旧缓存。
- 跟随每秒探测一次，页面隐藏暂停；同版本且已在末尾时不传正文。有变化则保守重读最多一个尾段，成功后替换旧画面。尾段 GET 使用 suffix range，并采用 GET 自身元数据与完成凭证，不带过期 HEAD 版本前置条件，避免探测与读取之间追加导致必然 412；仍校验读取过程中版本一致。错误、取消保持已显示内容并给出状态，不清空白屏，不拉全文，不拼接不同版本。
- 16–64MiB 显式全文加载有进度和取消；完成凭证及严格 UTF-8 解码成功后才交给 CodeMirror。纯文本降级和版本/摘要校验保存沿用第二阶段。大于 64MiB 不开放全文编辑。范围视图不渲染 Markdown/SVG 预览，避免把片段作为完整文档。
- HEAD 新增 `X-File-Id`、`X-File-Session`、`X-File-Max-Edit-Bytes`，均列入 CORS expose。服务端 PUT 同时受自身 64MiB 和执行端协商上限约束。该扩展不修改能力名；缺失新字段按旧 16MiB 上限处理。旧服务端未暴露新字段时也保守按 16MiB。

### 无法同时满足的要求与明确偏离

1. **无索引的任意位置全局行号**：给出字节 B 对应的真实行号需要知道 `[0,B)` 的换行数。通用文本没有该索引，远端也不扫描前文时，不能同时保证首次跳到 1GiB 末尾两秒和真实全局行号。因此从开头及相邻已知锚点浏览提供真实行号，其他位置明确“未知全局行号”，不编号。没有实现后台全文行数扫描，也不声称随机末尾行号验收通过。
2. **可靠增量追加**：现有弱版本不能证明旧前缀全部未变。仍返回 unknown，文件持续增长也可能伴随旧位置修改；同 inode、增长 size 或尾部重叠校验均不足以升级为 append。因此本次跟随是有界尾段刷新，不是已证明追加链上的纯增量传输。持续高速写入可能导致范围 412，UI 保留旧画面并继续下一轮探测重试。实现真正追加证明需要写入方协作或更强文件系统机制，不能以猜测通过验收。
3. **再次 core 发版**：第二阶段实际写入硬上限为 16MiB，与第三阶段 64MiB 编辑目标不符，必须发布 core 0.2.36（以及携带它的 CLI/Desktop）。不是只改前端阈值。分段阅读本身继续支持 0.2.35，0.2.34 及无能力执行端保持兼容预览。先兼容服务端、再共享 UI、后升级 core；本次只留本地提交，不发布。

### 验证与结果边界

- `node --test src/cocoder-ui-core/lib/__tests__/fileStream.test.mjs src/cocoder-ui-core/lib/__tests__/fileRanges.test.mjs`：范围/尾部/相邻 UTF-8 对齐、已知行号、未知尾部行号、变化失效、缓存 300 次浏览有界、旧 core 上限、17MiB 显式完整加载及保存、编码/完成凭证回归。
- `python3 -m pytest python_core/tests/test_file_stream.py python_core/tests/test_run_summary.py ../backend/tests/test_cocoder_file_stream_v1.py -q`（Desktop）：23 passed、1 skipped、28 subtests；包含真实 core→bridge 流转、四额度背压、取消、版本失效、17MiB 无改动保存字节和 mtime 一致、变更后拒绝旧版本覆盖、旧元数据上限协商。
- 可重跑浏览器 smoke：在 Desktop 安装有 Playwright 的环境运行 `node src/cocoder-ui-core/lib/__tests__/rangeBrowser.smoke.cjs`；可用 `FLOPS_PLAYWRIGHT_MODULE` 指定已有 Playwright 模块，`FLOPS_CHROME_PATH` 指定 Chrome。使用真实共享 React 组件、模拟字节服务，不连接生产服务；输出临时目录包含截图和测量 JSON。测试翻页、末尾、保守跟随、取消保留画面、数百次范围读取缓存上限、真实组件连续导航及视口 DOM 数量。
- 单次首段或末尾 HTTP 正文不超过 524292B；WS base64 加 HTTP 合计约 1.17MiB（不计 TLS/帧头），低于 2MiB；这是有界请求的推算和模拟计数，不是生产链路抓包。反复版本冲突及持续跟随的总流量不受“单次动作”指标约束。
- 本地 Chromium 的 mock 延迟、JS heap/backing store 不是生产三跳 P95 或浏览器进程 RSS。真实 WAN 首屏/跳末尾 P95≤2s、完整工作区进程内存增量≤128MiB、慢盘/Windows 取消≤1s 仍需部署条件实测，不宣称已验收。
- 完整后端测试和 server golden 仍受本地缺失 `FLOPS_TRANSPORT_PRIVATE_KEY_PATH` 阻塞（34 项收集错误）；未读取或改动生产密钥。steward golden 通过。双端生产构建结果及浏览器实测值见本次交付记录。


第三阶段本地实测（2026-09-21，Chrome headless，模拟 1GiB 文件服务）：

| 项目 | 结果 | 测量范围 |
| --- | --- | --- |
| 300 次范围读取后再 100 次组件导航、再 600 次范围读取 | 缓存 4 项，2097168B；视口 DOM 40 行 | 真实共享 React 组件 + mock 字节流 |
| 稳定 JS heap + backing store | 基线 6795024B，导航后 7942436B，再浏览后 8484678B；相对基线 +1.61MiB | CDP GC 后测量；不包括整个 renderer RSS |
| 跳末尾 20 次 mock P95 | 3.5ms | 仅本地读取/解码，不是网络/首屏绘制 P95 |
| 17MiB 全文编辑入口 | 进度、取消保留原预览、再加载成功；17825792 字符进入 complete_file | 浏览器组件与共享完整读取通道；CodeMirror 字节往返另有单测 |
| 双端生产构建 | Desktop webpack / Web Vite 均通过 | 保留现有 bundle 大小提示 |

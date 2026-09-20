# Cocoder 文件访问 v1 契约（第二、三阶段实施依据）

状态：设计已确定，尚未实现或注册能力。第一阶段只交付现有读取路径的真实标识。

## 当前状态与迁移

- `tool_snapshot`：工具本次返回的证据快照；不是当前文件。复制、下载只导出快照。
- `compat_preview`：现有 Cocoder 摘要接口，所有执行端当前均属于此路径。即使 truncated=false，也不升级为完整文件：旧接口可能忽略非法 UTF-8 字节，且没有稳定版本契约。
- `complete_file`：保留给新协议。仅在同一版本的全部原始字节接收成功、解码成功、长度校验及终止帧校验通过后进入。收到部分字节或新能力位本身不足以进入此状态。
- 新协议的 `range_preview` 是第三阶段分段只读状态，不能标为完整文件。
- 未识别的能力、离线执行端、旧服务端响应都不能乐观升级状态。旧摘要路径继续工作，不通过 shell 模拟新协议。
- 第一阶段不改变读取、保存保护、媒体上传、core/CLI 版本。正文中的历史截断标记原样保留；无法由旧响应确定的省略数量、原始行号不得推算。

## 能力与权限

能力名：`executor.files.read_stream.v1`。仅实现全部下述读取、身份、取消、末尾和续读语义的执行端才能声明。

能力声明是协议协商，不是权限授予。每个请求仍校验用户、执行端归属、路径权限及当前连接；不得仅凭缓存键或 request_id 授权。Agent 与 UI 使用同一文件访问服务，模型输出预算在工具适配层应用。能力不包含写入授权。

## HTTP 表示与范围

新端点命名在实施阶段接入路由；本阶段不新增可调用端点。

- 文件内容响应为原始字节，Content-Encoding 为 identity，不能先解码、插入提示或截短行。Content-Type 可携带探测结果但不替代字节完整性。
- HEAD 返回当前文件元数据、Content-Length、强 ETag、Accept-Ranges: bytes，不扫描全文计数行。
- GET 无 Range：200，当前有限版本的完整字节流。
- GET Range: bytes=start-end（两端包含）、bytes=start-、bytes=-suffixLength：206，Content-Range: bytes start-end/size，Content-Length 为实际选中长度。末尾读取直接支持 suffix range。
- 范围必须按 RFC 9110 校验；首版仅支持一个范围，多范围明确拒绝，不静默拼接；合法但不可满足的单范围返回 416 和 Content-Range: bytes */size。
- 空文件无范围 GET 返回 200、长度 0；任意不可满足范围返回 416。
- 缓存续读必须带 If-Match（强 ETag）；不匹配返回 412。不得回退成下载新版本全文。首版客户端不使用 If-Range；服务端若支持它必须遵守标准的失配 200 语义。
- ETag 是协议保证的不可混用版本标识，不能把 size+mtime 或头部 hash 包装成强 ETag。实施需为版本提供可验证稳定性；无法保证时返回版本冲突，不宣称完整成功。
- 总行数、任意窗口的全局行号不是 v1 必填字段；未知为 null，不以展示行号替代原始行号。超长行跨块时字节连续，UI 可标记行片段，不能插入伪造换行后允许保存。

## 文件身份与元数据

元数据结构（字段名规范）：

```
executor_id: string
executor_session_id: string  # core 重启/重连导致身份命名空间变化时更换
file_id: string              # 不透明，当前会话内底层文件对象身份；路径不等于身份
canonical_path: string
version: string              # 对应强 ETag，客户端不得解析
size_bytes: integer >= 0
mtime_ns: string             # 十进制字符串，避免 JS 精度损失；仅用于提示/探测
change_kind: unchanged | append | reset | unknown
previous_version: string | null
verified_prefix_bytes: integer | null
```

缓存键至少包含 executor_id、executor_session_id、file_id、version、字节范围。canonical_path 是授权和显示信息，不代替文件身份。mtime_ns、size_bytes、头部 hash 单独或组合都不能证明内容未变。

## 读取生命周期与转发

一次逻辑读取对应唯一 request_id，禁止每个数据块创建独立工具任务。执行端打开文件后发送 metadata，再发送连续字节块，最后发送 end；失败发送 error。服务端边收边转，不聚合全文 JSON，不走 COS。

内部元数据至少包括 request_id、file_id、version、选中区间 start/end_exclusive、snapshot_size。数据块携带 request_id、sequence、absolute_offset 和原始二进制 payload。结束帧带 request_id、bytes_sent、version、complete=true。区间采用半开表示，HTTP 层负责与包含式端点转换。

接收方校验 offset 连续、序号、长度和终止帧，缺块/重叠/重复/提前断连均不能认定完整。HTTP 头发出后的版本失效必须中断响应，不能插入 JSON 错误污染正文；客户端丢弃未完成版本。鉴权、文件不存在、权限不足、版本冲突在响应头之前分别使用 401/403/404/412；执行端断连为可重试的传输失败。

分块建议 256KiB；单请求转发正文缓冲上限 4MiB。必须有背压，慢客户端不能令执行端或服务端无限缓存。

客户端 AbortSignal/连接断开 → 服务端取消 request_id → 执行端停止读盘并关闭句柄。取消幂等；结束与取消竞争时只接受一个终态。断连必须有资源超时回收；取消目标 1 秒内停止持续工作，允许在途数据到达。

## 末尾、追加与轮转（第三阶段必需）

每次读取都针对有限 snapshot_size，不能把不断增长文件作为永不结束的全文 GET。

1. 到末尾使用 suffix range，返回该版本的绝对字节范围，不先扫描总行数。
2. 跟随使用有界请求循环：记录 file_id、version、已消费的 end_exclusive，然后探测后续版本。
3. 仅执行端能证明新版本完整保留旧前缀时，change_kind=append，previous_version 指向旧版本，verified_prefix_bytes 覆盖已消费部分；客户端才可复用旧缓存并读取新增范围。
4. 同大小修改、缩短、轮转替换、身份变化、无法证明仅追加：reset/unknown，旧缓存失效；提示文件已变化并重新取末尾，不拼接两个版本。
5. 部分 UTF-8 字符和末尾未结束行在相同追加链内保留增量解码状态；reset 清空该状态。
6. 不承诺只靠 mtime/inode/size 得出追加证明；第二阶段实施必须解决稳定版本/前缀证明后才能声明能力。无法证明时保守失效是符合契约的行为。

## UI 边界与写入前置条件

目标策略：<=16MiB 自动完整加载；16–64MiB 默认分段只读、显式加载全文编辑；>64MiB 分段只读。全部阈值集中于共享 UI；本阶段不启用。

完整解码失败不允许忽略非法字节后保存。范围预览永远不能作为完整文件提交。第二阶段写入必须携带加载版本并检测外部改动，安全完成文件替换；不得把新读取能力当作已经具备原子并发写入能力。对不配合的外部写进程不宣称事务保证。

## 验收矩阵

覆盖空文件、CRLF、跨块 UTF-8、单行 120K 字符、5.86MB COLMAP、1GiB 日志、尾部无换行、追加、同大小改写、截短、轮转、core 重启、慢消费者、取消、断连、越权、412/416、旧能力回退。Desktop/Web 相同状态、正文与阈值；Agent 读取 500KB 之外范围无缺口或重复。

规范参考：https://www.rfc-editor.org/rfc/rfc9110 （Range、Content-Range、ETag、If-Match）。本契约不修改 COLMAP 或其他原生文件格式。

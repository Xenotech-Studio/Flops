# 磁盘透镜 (Disk Lens) — 设计草案

只读分析 + 设计产出，未动代码。等拍板后再拆实施 PR。

---

## A. SpaceSniffer 机制拆解（来自官方 User Manual，非道听途说）

关键原语，按对我们有用的程度排序：

1. **扫描与过滤解耦，过滤永不触发重扫**：filter 是加在已缓存扫描树上的一层视图变换，"filtering is applied to the view and not to the smart cached data"。扫描线程/过滤线程各自独立跑。
2. **"未知空间" (unknown space) 占位符**：一个虚拟节点，代表"已知存在、尚未探明"，只在当前视图的根显示，随扫描推进而收缩。这是"先出大致结构后细化"的核心可视化原语——而且它顺便把权限错误也吸收掉了：扫不动的目录永远停在"未知"里，不会让整个扫描失败。
3. **"可用空间" (free space) 占位符**：同样是合成节点，只在扫根路径为一个磁盘/挂载点时才有意义（需要总容量参照）。
4. **主扫描 + 子扫描（zoom 强制扫描）**：双击进某个文件夹时可以对着这个子树单独强制扫一遍，不用等主扫描扫到它——避免"我明明点进去了却要等全局扫完"。每个 view 同时只允许一个子扫描进程。
5. **利用 OS 文件系统事件做增量патch，而非重扫**：同一路径开两次视图，只扫一次，共享缓存；外部文件变化通过 OS 事件实时 patch 进缓存树并让对应元素"闪烁"提示。
6. **显示层裁剪 ≠ 数据层裁剪**：递归深度上限、最小像素尺寸只影响"画不画"，不影响"扫不扫/记不记"——被裁掉的元素仍在内存树里，可以通过导出功能找到。这是"视图定期从完整状态里重新取样"而不是"数据本身是流式增量"的证据。
7. **删除不是自己做的**：SpaceSniffer 本身只读，删除是转发给 Windows 资源管理器右键菜单在真实路径上执行的。手册专门有个警告框：如果一个文件夹在被 filter 缩小显示范围时被删除，删掉的是**整个真实文件夹**，不是过滤后可见的那部分——filter 从不限制破坏性操作的作用域。
8. **动画/重绘节流是交互驱动的**：用户不碰视图时降低刷新率给扫描让 CPU，一动鼠标就提频；"no screen update is done if no new information is gathered"。

**值得抄的**：#1（扫描/过滤分层）、#2（未知空间占位，间接解决权限错误处理）、#4（聚焦路径优先扫描）、#6（服务端裁剪+客户端仍可访问全量的原则）、#7 的警告（我们做原生删除，必须显式规避同样的坑）、#8（节流重绘）。

**不需要抄/不适用的**：#3 free space（我们大多数场景是扫任意文件夹而非整盘，容量参照意义不大，留到 M3 按需加）、NTFS ADS 扫描、tag 系统、Export 模块——这些是 Windows 桌面软件的历史包袱，不是"渐进扫描"这个核心机制的一部分。

**说明**：SpaceSniffer 不开源，以上是从官方用户手册（行为描述）反推的机制，不是源码级验证。下面 B 节的调度算法（BFS 优先广度、按已知大小优先深挖）是我们自己给出的可行方案，不是"抄 SpaceSniffer 内部实现"，特此注明避免误导用户以为这是已验证的移植。

---

## B. Executor 扫盘工具设计

### B.1 已有架构基础（决定了下面怎么设计）

- Cocoder 前端到执行端的通道统一是 `/api/cocoder/*`：浏览器发一次 `POST`，服务端经 `_cocoder_require_online_executor` 做能力位校验后，通过执行端的常驻 WS 控制通道（`/api/ws/executor`）转发一次 `run_tool` 请求并同步等结果——**看起来是 REST，底层是一次性 RPC-over-WS，不是轮询，也不是新协议**。所有 `run_tool` 调用统一走 `_send_run_tool_and_wait_stream`（`server.py:11548`），该函数已经预留了 `stream_chunk` 中转能力，但目前所有 `/api/cocoder/*` 端点都传 `stream_sink=None`（`server.py:5636`），即没有真正用起来。
- 执行端工具实现在 `FlopsDesktop/python_core/shared/service/runtime_service.py`，是一条 `if tool_name == "...":` 的大分发链（约 6634 行起），不是装饰器注册表。
- 能力位表 `LOCAL_TOOL_CAPABILITY_REQUIREMENTS`（`backend/agent/tools/tool_defs.py:1209`）把 tool name 映射到所需 capability 字符串；执行端在 `_base_executor_capabilities()`/`_get_executor_capabilities_list()` 里手动维护一份对应的能力清单（两处平行维护，非自动派生）。**`"executor.files.delete"` 已经被每个执行端声明，但目前没有任何工具引用它——是个悬空能力位**，我们可以把它捡起来用，也可以另开一个专属位，见 B.5。
- 唯一真正的"流式 WS"是 `/api/ws/terminal`（`server.py:10391`），专为终端 PTY 设计，query string 鉴权，双向 JSON 帧。这是系统里除执行端控制通道外唯一的第二条 WS，**不建议为扫盘再开一条**——扫盘的"流式"需求本质是"轮询取快照"，不是"逐字节转发"，语义上更贴近 `/api/cocoder/*` 的一次性调用模式，而非终端那种持续双工流。

### B.2 核心决策：传输层用"轮询快照"，不是 SSE/WS

**这条决策被用户质疑过一次，已重新调查落实，结论不变但理由改写——原先"没有现成流式通道"的说法不准确，实际情况更具体。**

#### 重新调查：现有流式通道到底是什么，扫盘能不能接

调查结论：**流式通道确实存在，而且用户举的例子（subagent、本地命令行输出、文件上传进度）都是真实先例**——但它们全部建立在同一套机制上，这套机制的绑定方式决定了扫盘接不进去：

- 核心中转点是 `_send_run_tool_and_wait_stream`（`server.py:11548`）：执行端通过 WS 控制通道把 `stream_chunk` 事件发回来，服务端接到后调用调用方传进来的 `stream_sink(...)`。这一层是通的，`local_exec_command` 的实时输出、`local_file_to_attachment_url` 的上传进度（`runtime_service.py:3982` `use_cos_progress_sse`）、以及 agent 工具调用的中间过程，走的都是这条路。
- 但 `stream_sink` 最终去哪：`server.py:8905` 有一个**进程内、单消费者**的 `_executor_pending_tasks: Dict[task_id, asyncio.Queue]`，每次调用临时注册一个 queue，只有发起这次调用、且**当前还开着**的那一个 HTTP 响应能读到它。真正把这个 queue 转成浏览器能看到的 SSE 的，只有两处：`POST /api/conversations/{id}/chat_v2`（真·聊天流，绑定 `conversation_id`/`run_id`）和 `POST /api/tools/test/stream`（一个开发者用的工具测试沙盒页面，绑定一个固定的哨兵 `conversation_id`，不可重连、单次请求即失效）。**换句话说，现有的"流式"全部是"某个已经开着的 HTTP 请求，绑定在一次 agent 工具调用或一次会话上"，不是一个可以被任意 UI 独立订阅的通用通道。**
- 磁盘透镜的扫描是**点右键菜单直接触发的浏览器 UI 动作**，不经过 agent、没有 conversation_id、没有 run_id——它天然没有地方可以挂进这套"绑定一次 HTTP 请求"的机制,除非新造一层"任意 task_id 都能被重新订阅"的路由（这套东西目前完全不存在）。
- 系统里唯一一条**不绑定 conversation、只绑定 user_id、连接本身可以独立打开**的推送通道是 `/api/conversations/inbox/stream`（inbox SSE，`server.py:13150`），本质是给 ⏳ 后台任务/新消息提醒用的。它确实证明了"设备/任务粒度的推送"是可行的（`remote_dictation`/`remote_mic_invite` 两个事件类型只带 `device_id`，不带 `conversation_id`），但它的消息类型是前端 `ConversationList.jsx` 里手写的 if/else 白名单，新增一个类型要去改这个文件；而且它至今只推送小体量的状态字符串/布尔值，从没扛过"一棵持续增长的树"这种结构化载荷；重连后的状态恢复（`running_bg_tasks` 那套记账）从 Redis key 名到内部索引全部是按 `conversation_id` 设计的，磁盘扫描要接进来等于要重新做一遍这套按 `device_id`/`task_id` 记账的机制。
- 而且，**Cocoder 自己现在压根没有用 SSE/WS**：`CocoderFileView.jsx`（`setInterval` 轮询文件状态）、`useCocoderDeviceList.js`（每 6 秒轮询设备列表）都是轮询。也就是说轮询快照不是"退而求其次"，而是**跟 Cocoder 现有代码同一种心智**；反倒是伸手去接聊天流式，是在借用一套专门为"conversation 内一次工具调用"设计、跟 Cocoder 的触发方式（无会话、UI 直接触发）不匹配的机制。

三个候选，结论不变但把"SSE"这行的优缺点改准确：

| 方案 | 优点 | 缺点 |
|---|---|---|
| 新开一条 WS（仿终端通道） | 真正推送，delay 最低 | 引入第二种流式协议维护成本；执行端还要维护每条 WS 的生命周期；和现有 `/api/cocoder/*` 一次性调用心智不一致 |
| 接入 inbox SSE | 唯一真正"连接独立于会话、按用户/设备推送"的现成通道，执行端 `stream_sender`/`meta_sender` 这一端确实是现成的（`runtime_service.py:6762` 已经给任意 local 工具调用都插好了 chunk/meta 发送口子） | 中间这层——从 `stream_chunk` 路由到 inbox SSE 而不是 `_executor_pending_tasks`、按 `device_id`/`task_id` 而非 `conversation_id` 记账重连状态、`ConversationList.jsx` 里加新消息类型分支——目前完全不存在，是要新建的基础设施，不是复用；而且没有先例证明这条通道能扛住持续增长的树状载荷 |
| **轮询快照（推荐）** | 零新增传输层，完全复用 `/api/cocoder/*` 的一次性 HTTP 调用模式，也是 Cocoder 自己现有两处轮询（`CocoderFileView.jsx`、`useCocoderDeviceList.js`）的同款心智；执行端只需维护一份"扫描中的树状态"，无需管理连接生命周期；天然幂等、断线重连无感 | 有轮询间隔造成的延迟（可接受，~800ms~1.2s） |

**推荐不变，仍是轮询快照**，但理由更实在了：不是"没有流式通道"，而是"现有流式通道全部绑死在 conversation/run 一次性 HTTP 请求上，磁盘透镜这种无会话的 UI 直触发任务接不进去，接进去要新建一层目前不存在的路由/记账基础设施"。另外一个独立的类比支撑：SpaceSniffer 自己内部也是这个模型——扫描线程持续修改内存中的树，渲染线程周期性地从这棵树取一份当前状态重绘，两者用锁分离，不是逐条推送重绘指令。轮询快照对这个内部架构做了忠实映射，只是把"渲染线程"搬到了浏览器端，把锁换成了 HTTP 往返。

**留一个可选的 M3 加强项，不进 M1/M2**：用 inbox SSE 发一个轻量的"提示型"事件（`{type: "disk_scan_progress", device_id, scan_id, generation}`，不带树数据本身），前端收到就立刻发一次快照请求，没收到就继续按固定间隔轮询兜底——这样能把平均延迟从"轮询间隔"降到接近实时，同时数据本体依然走轮询快照，不需要把 `_executor_pending_tasks`/重连记账那套东西按 device_id 重做一遍。这是"用现成通道传个提醒信号"和"把现成通道改造成能传大数据的新基础设施"之间工作量差一个数量级，值得分开决策：提醒信号型的加强项性价比高，可以等 M1/M2 跑起来之后再评估要不要加；把 inbox SSE 或聊天流改造成真正的通用大数据推送通道,是一个能让"所有非对话型长任务 UI"受益的独立基础设施投资，不建议为磁盘透镜一个功能单独承担。

### B.3 执行端形态：常驻扫描器（线程），不是子进程、不是前端逐层遍历

- **不做前端驱动逐层遍历**：treemap 的矩形面积编码的是"这个文件夹的总递归大小"，这意味着即使只是画根目录第一层，也必须知道每个子文件夹的完整子树大小——没有"只扫第一层就能正确画图"这回事。所以懒加载（用户点开哪层才扫哪层）在树形浏览器里可行，在 treemap 里从根本上不成立：必须有一个跑在后台、覆盖全树的扫描过程，前端只是不断"偷看"它当前的进度。
- **不用子进程**：python 的 `os.scandir`/`os.walk` 已经是跨平台的阻塞系统调用封装，没有必要额外承担 IPC 序列化开销；子进程唯一的好处（CPU 隔离）在扫盘这种 I/O bound 场景意义不大。
- **用线程**：`runtime_service.py` 跑在 asyncio 事件循环上（参考既有教训——同步 redis-py 调用曾经钉死过事件循环），扫描是阻塞的系统调用，必须放到独立线程（或一个 4~8 worker 的 `ThreadPoolExecutor`）里跑，绝不能直接在协程里跑 `os.walk`。扫描线程往一棵加锁保护的内存树里写，`snapshot` 请求处理协程用 `run_in_executor` 取锁、拷贝/裁剪、序列化，全程不阻塞事件循环。

### B.4 调度策略（"先粗后细"的具体机制）

两阶段、可并行：

1. **广度优先探明结构**（对应 SpaceSniffer "先出大致结构"）：工作队列按目录深度出队，`os.scandir` 每个目录只拿一层，文件立刻可以定 size（`stat()` 便宜），子目录先标记为 `size: null, complete: false` 占位。这一步几秒内就能让浏览器画出整棵树的"骨架"（有名字、层级，文件大小已知，文件夹大小待定）。
2. **深度优先聚合定尺寸**：worker 从已探明的骨架出发，优先递归"目前已知包含内容更多/更大"的子树（利用第一阶段已经摸到的文件大小做启发式排序），逐层把子树总和向上冒泡，标记 `complete: true`。已完成聚合的祖先节点尺寸此后只会变化很小（除非并发有外部写入），治理了"越往后越准"的自然收敛。

聚焦优先级（对应 SpaceSniffer 的"子扫描"）：浏览器每次轮询快照时带上 `focus_path`（当前正在看/刚下钻进的目录），执行端把这个路径的调度优先级临时提到最前，不用等主扫描轮到它——这把"轮询"和"聚焦优先"合并成了同一个请求参数，不需要额外的"强制子扫描"接口。

### B.5 数据结构与消息格式

```ts
type TreeNode = {
  name: string
  path: string
  kind: "file" | "dir" | "symlink" | "error"
  size: number          // 磁盘占用字节数（见下方口径说明）
  mtime?: number
  complete: boolean     // false = 子树仍在聚合中，size 会继续增长
  children?: TreeNode[] // 仅 dir 有；按 size 降序，最多 top_n 个
  childCount?: number   // 真实子项总数（可能大于 children.length）
  otherSize?: number    // top_n 之外的子项总大小，前端合成一个 "+N 项 · X GB" 的占位矩形
}
```

- **size 口径**：默认取磁盘占用（Unix 上 `st_blocks * 512`），而非逻辑大小（`st_size`），和 SpaceSniffer 的默认过滤口径（`disksize`）一致，能正确反映稀疏文件/簇对齐带来的"实际占地"。Windows 上 Python `os.stat().st_size` 没有等价的簇占用字段，M1/M2 先退化成逻辑大小，M3 如果要精确对齐再考虑 `GetCompressedFileSize`（低优先级）。
- **symlink**：一律 `follow_symlinks=False`，只把符号链接本身记成一个零/极小体积的叶子节点，绝不递归进目标——直接规避符号链接环，不需要额外的环检测逻辑。
- **跨设备边界**：可选 `stay_on_device`（默认开），用 `st_dev` 比较，行为等价于 `du --one-file-system`，避免扫穿 bind mount / 网络挂载 / `/proc`、`/sys` 这类虚拟文件系统。
- **权限错误**：`PermissionError`/`OSError` 时把该节点标成 `kind: "error", size: 0, complete: true`，不中断兄弟节点或父扫描——直接对应 SpaceSniffer "未知空间"里"扫不动的部分永远留在未知里"的处理方式，只是我们没有做"未知空间"这个视觉占位（因为我们大多数场景不是扫整盘，没有容量基准），而是把它变成一个能被看见、能被 hover 出"拒绝访问"提示的普通叶子节点，等价效果、实现更简单。
- **百万文件目录**：靠两处兜底——(a) `children` 永远只带 `top_n`（如 200）个，其余折进 `otherSize` 合成节点；(b) 快照请求可以指定 `max_depth`，超出深度的子树只汇总不展开。这是对既有教训（工具输出必须在入口限长，而非事后补救）的直接应用。

**RPC / HTTP 接口**（新增 4 个 `local_*` 工具 + 4 个 `/api/cocoder/*` 端点，形状与 `list_dirs`/`exec_command` 等现有端点一致）：

```
POST /api/cocoder/disk_scan_start
  { device_id, path, options?: { topN, maxDepth, stayOnDevice } }
  -> { scan_id }

POST /api/cocoder/disk_scan_snapshot
  { device_id, scan_id, focus_path?, top_n?, max_depth? }
  -> { status: "scanning" | "done" | "error", root: TreeNode, generation }
     // generation 单调递增，前端用来丢弃乱序/重复的轮询响应

POST /api/cocoder/disk_scan_stop
  { device_id, scan_id }
  -> { ok }
     // 关闭 lens tab 时调用，释放执行端的扫描线程/内存树

POST /api/cocoder/disk_delete
  { device_id, path, expect_kind: "file" | "dir" }
  -> { ok, freed_bytes? }
```

### B.6 删除设计

现有唯一的"删除某路径"先例是 agent 工具 `local_delete`（`runtime_service.py:3287`），是个两阶段、经云端小模型安全复核的重流程：第一次调用只做预检（walk 统计 file/dir count、总字节数，`_preflight_delete_stats`），返回 `requires_double_check`；服务端触发云端复核（`backend/agent/tools/sensitive/review.py`），用户在聊天里对着一张 `LocalDeleteCard` 走 `awaiting_confirmation` 决策，复核通过后**由服务端**带上 `__double_check_approved` 再调一次才真正 `shutil.rmtree`/`unlink`。这套流程是为"LLM agent 背着用户做了个决定，需要人补一道审"设计的。

注意两阶段的**放行标志由服务端注入，不是调用方给的**：`__double_check_approved` 是内部参数，模型自带的会在 `flops_runner._stage_tool_slot` 被剥掉（`_strip_model_internal_args`），`/api/tools/test[.stream]` 直连通道同样剥。所以"第一次只预检、第二次才真删"这条契约由服务端保证，不依赖模型或调用方自律——磁盘透镜若要复刻，也必须走同一套服务端注入。

磁盘透镜里的删除不是这个场景——用户是在自己盯着 treemap、看着这块矩形有多大之后手动右键删除的，视觉确认本身已经比云端复核更直接。所以**不建议**磁盘透镜的删除走 `local_delete` 的云端复核链路（多一轮网络往返、多一次模型调用，对一个"我刚刚亲眼看到这文件夹 3GB，我要删"的操作是不必要的延迟）。

推荐：新增一个轻量、同步的 `local_disk_delete` 执行端方法 + `/api/cocoder/disk_delete` 端点：
- 复用 `_preflight_delete_stats` 的**产出形状**（size/count）在confirm 弹窗里展示，但不需要重新跑一次 preflight walk——磁盘透镜的扫描树本身就是现成的 preflight 结果，直接从已有 `TreeNode` 读 `size`/`childCount` 就够了。
- 保留 `local_delete` 里"拒绝删除 workspace 根目录"这条硬规则，不能丢。
- 执行前做一次轻量 revalidate（`stat` 一下确认路径还存在、`kind` 没变），避免"树画出来之后、真删之前"这段时间窗口里路径已经被移动/替换导致误删。
- 能力位：`executor.files.delete` 目前声明了但没人用，正好可以给这个新端点消费；是否同时也回头把 `local_delete` 接上这个能力位是一处独立的既有代码清理，跟磁盘透镜没有强耦合，留给用户按需决定，不在本设计的关键路径里。
- 前端确认用 `ConfirmDialog`（不是 `window.confirm`）——因为要展示"大小、项目数"这种结构化内容，`window.confirm` 只能放纯文本；`git-util-ui-core` 的先例是"每个 core 自带一份 `ConfirmDialog` 副本"（不跨子模块反向 import），磁盘透镜的渲染子模块照此惯例自带一份。
- 删除成功后：调用 `notifyFsWrite({deviceId, path: parentDir})`（已有的文件树刷新广播）+ 一个新的 `diskLensViewRegistry.notifyDiskWrite(...)`（仿 `gitViewRegistry.js`/`cocoderFileTreeRegistry.js` 的同款注册表），让所有开着的、祖先路径覆盖到这次删除的磁盘透镜 tab 都重新拉一次快照。

### B.7 跨平台

`os.scandir`/`os.stat`/`os.walk` 三个平台通用，这也是我们**不**采用 `gitBatch.js`/`gitBatchPs.js` 那种"POSIX sh + PowerShell 双实现"套路的原因——那套路是因为 git CLI 本身要在两种 shell 里被拼命令行调用；扫盘不需要调用外部命令，纯 Python 标准库就能做完，直接是"一开始就平台无关"，不必在"Unix 优先"和"逐平台开发"之间选，两者的折中方案（写一份 Python 实现）本来就同时满足两边。已知的 Windows 专属坑（留给 M3 验证）：
- Junction/reparse point 在 `os.scandir` 下 `is_dir(follow_symlinks=False)` 的语义和真符号链接不完全一致，需要实测确认不会导致重复计数或死循环。
- `st_dev`-based 跨设备边界在 Windows 上的行为需要验证是否等价于"不跨盘符"。
- 磁盘占用口径（`st_blocks` 无 Windows 等价物）见 B.5。

---

## C. 前端设计

### C.1 结构对齐 git 面板的双层先例

沿用 `cocoderGitAdapter` + `git-util-ui-core` 的分层，做一套对称的：

```
cocoder-ui-core/lib/cocoderDiskLensAdapter/
  cocoderDiskLensProvider.js   # 实现 DiskLensProvider 契约：
                                #   startScan(path) -> scanId
                                #   getSnapshot(scanId, {focusPath, maxDepth, topN}) -> TreeNode
                                #   stopScan(scanId)
                                #   deleteEntry(path, kind) -> result
                                # 内部调用 cocoderFs.js 里新增的
                                # cocoderDiskScanStart/Snapshot/Stop/Delete 包装函数
cocoder-ui-core/lib/diskLensViewRegistry.js   # 仿 gitViewRegistry.js，(deviceId, path) 前缀匹配，
                                                # 供删除/外部文件变更事件触发已开 lens tab 重新取快照

disk-lens-ui-core/            # 新的兄弟子模块，宿主无关（不反向 import 宿主目录，遵循
                                # git-util-ui-core README 明确写的反例）
  App.jsx                     # <DiskLensApp diskLensCtx={{provider, host, channel}} visible />
  TreemapView.jsx             # 布局 + 渲染 + 下钻/面包屑状态机
  squarify.js                 # 纯函数 squarified treemap 算法（~100 行，无依赖）
  Breadcrumb.jsx
  Tooltip.jsx
  DeleteConfirmDialog.jsx     # 子模块自带一份，同 git-util-ui-core 的 ConfirmDialog 惯例
  ConfirmDialog.jsx           # 同上，子模块自带副本
```

`HostBridge` 复用 git 面板已有的形状（`openFileInEditor`、`openTerminal`、`copyToClipboard`），磁盘透镜暂不需要新增桥接方法（"在系统文件管理器里定位"是个不错的加分项，但目前代码库里哪个模块都没有这个能力，M1/M2 不做，留给 M3 按需评估）。

### C.2 Treemap 渲染：div + CSS，不用 Canvas

万级节点确实是 Canvas 的经典适用场景，但**我们不会同屏渲染万级节点**——服务端快照本身就把每层 `children` 截到 `top_n`（如 200），加上 SpaceSniffer 式的"同屏递归深度上限"（配置成 2~3 层），同时可见的矩形数量始终是几百量级，不是万级。这个量级下 div+CSS 的优势（原生 hover/click 事件、不用手写命中测试、CSS transition 免费拿到动画）超过 Canvas 的吞吐优势。先按 div+CSS 做，如果 M1 profiling 发现问题再退到 Canvas。

`squarify.js`：经典 Bruls/Huizing/van Wijk squarified treemap 算法，输入一组 `{size}` 节点和一个矩形区域，输出每个节点的 `{x, y, w, h}`，纯函数、无副作用、~100 行，容易单测。

### C.3 渐进更新的重排策略

- 轮询周期 800ms~1.2s（对应 SpaceSniffer DynaSmooth 的"没有新信息就不重绘"节流思路，避免每次轮询都硬重排造成视觉抖动）。
- **稳定 key = 子节点 path**，React 天然会复用/动画同一个 DOM 节点跨快照的位置尺寸变化——不需要自己写动画引擎，`left/top/width/height` 上挂 CSS transition（300~500ms ease）就能得到"矩形随扫描长大"的效果。
- **新出现的节点**：从 0 尺寸/透明度渐入，而不是突然跳出来。
- **不做**"重排硬对齐"这种复杂度（比如强行保证同一节点在多次快照间保持同一相对位置以最小化跳动）——squarify 每次都是全量重新布局，位置漂移是可接受的代价，换取实现简单。
- `status: "done"` 后停止轮询；lens tab 切到后台（keep-alive pool 判定不可见）时暂停轮询，回到前台再恢复——这条完全复用现有 git 面板 keep-alive pool 已经写好的"后台 tab 不发多余请求"心智。

### C.4 Tab 接入（对称 git tab 的现成路径，改动量很小）

按 explore agent 报告里给出的具体清单：

1. `cocoder-ui-core/lib/cocoderLensTab.js`：镜像 `cocoderGitTab.js`，`lens:{deviceId}:{absPath}` 前缀、`lensTabKeyFor`/`parseLensTabKey`/`isLensTabKey`。
2. `Chat.jsx`：`openCocoderDiskLens`/`closeCocoderDiskLens`（复制 `openCocoderGitGraph`/`closeCocoderGitGraph`，`Chat.jsx:2663`），`cocoderOpenFiles` memo 加一个 `isLensTabKey(k)` 分支。
3. `CocoderPane.jsx`：`CocoderFileTab` 加 `kind === "lens"` 的图标/标题分支；仿 git pool（`CocoderPane.jsx:591`）加一个 lens keep-alive pool。
4. 新组件 `CocoderDiskLensView.jsx`（镜像 `CocoderGitView.jsx`），挂载 `disk-lens-ui-core` 的 `<DiskLensApp>`。
5. Persist/restore：**零 schema 改动**——`open_files` 数组是纯字符串 key 列表，`lens:` 前缀会跟 `git:` 前缀一样"顺便"被现有 hydrate 逻辑带过去，只需要在下游消费处（`cocoderOpenFiles` memo）加一个分支即可，不需要动 `persistCocoderLayout`/hydrate 的整体结构。

### C.5 右键菜单接入

`CocoderFileTree.jsx` 的目录菜单（`hasDirMenu`，`CocoderFileTree.jsx:177`）已经是"终端 + Git 仓库"两个入口共存的地方，模式已经验证过。磁盘透镜入口不需要 Git 入口那种"探测是不是仓库根目录"的异步 probe（任意目录都能扫），更接近终端入口的简单形态：加 `onOpenDiskLens` prop，加进 `hasDirMenu` 的判定，加一个菜单项（离线设备时 disable），从 `Chat.jsx` 的 `openCocoderDiskLens` 一路经 `CocoderPane.jsx`（已有先例在 1005/1100 行透传 `onOpenGitGraph`/`onOpenTerminal`）穿透下去。

### C.6 能力位门控（复用现有双层模式）

- **主动**：仿 `CocoderSearchPanel.jsx:305` 的模式，拉一次设备列表缓存 `deviceId → capabilities[]`，`caps.includes("executor.files.disk_scan")` 为 false 时菜单项直接置灰/隐藏，不发请求。
- **被动兜底**：仿 `isMissingPreviewCapability`（`cocoderFs.js:381`），写一个 `isMissingDiskLensCapability(err)` 嗅探 400 错误文案里的 `missing capabilities` + `disk_scan`，用于缓存过期/设备刚重启等边界情况。

---

## D. 分期

### M1 — 最小可用（静态单层）
- 单次（非渐进）扫描一个目录，深度上限 2 层，每层 top 100 子项，扫完才整体返回。
- `squarify.js` + div/CSS 静态 treemap，hover tooltip，点击矩形下钻（重新请求子目录快照，替换视图），面包屑可退回。
- tab 接入完整（`lens:` key、右键菜单、能力位门控、persist/restore）。
- 不做删除，不做轮询/渐进刷新（扫描期间只显示 loading）。
- **验收标准**：在线且有能力位的执行端上，任意目录右键"磁盘透镜"→ 新 tab → 几秒内看到该目录直接子项按字节大小铺成的矩形；点击文件夹矩形下钻，面包屑能退回；关闭再重开 tab（或刷新页面）能通过 layout persist 恢复到同一个 lens tab；在 macOS/Linux 执行端上对一个真实几 GB 的目录测试，确认扫描过程不阻塞执行端事件循环（用现有卡死诊断手段核实，不出现 stall）。

### M2 — 渐进流式 + 删除
- 执行端扫描改为后台线程 + BFS 摸骨架/DFS 优先聚合的两阶段调度，`scan_id` 生命周期（start/snapshot/stop）落地。
- 前端改轮询（800ms~1.2s），`status: scanning|done` 驱动是否继续轮询，矩形随快照更新做 CSS transition 软重排。
- 下钻时把 `focus_path` 带进轮询请求，触发执行端对该子树的调度优先级提升。
- 删除：右键矩形→`ConfirmDialog`（用扫描树已有的 size/count，不用二次 preflight）→ `/api/cocoder/disk_delete` → 成功后触发 `notifyFsWrite` + `diskLensViewRegistry` 通知同设备下所有覆盖到该路径的 lens tab 重新取快照。
- **验收标准**：对一个 10 万+ 文件的目录开磁盘透镜，1~2 秒内看到粗略结构，随后几秒内矩形持续精化、无明显卡顿、执行端不 stall；扫描进行中执行删除不崩溃扫描线程（树的锁要覆盖并发读写）；权限拒绝的子目录显示为可 hover 出"拒绝访问"提示的独立节点而不是让整个扫描失败；从磁盘透镜删除一个文件夹后，父节点尺寸在下次快照里正确缩小，且系统文件树（若同时开着）也能看到刷新。

### M3 — 过滤 / 多 tab 优化 / Windows
- 过滤栏（名称通配/大小/修改时间），客户端在已缓存快照树上做实时过滤，不触发重扫（对齐 SpaceSniffer "filter 只作用于 view"）；若过滤需要看到 top_n 之外的内容，再考虑一个专门的服务端过滤快照请求。
- 多 lens tab 并发场景的 keep-alive pool 调优：后台 tab 暂停轮询、单设备并发扫描数上限、必要时清空/复用已完成的 `scan_id`。
- Windows 执行端验证：junction/reparse point 是否会重复计数或死循环、`st_dev` 跨盘符边界是否等价、（可选）`GetCompressedFileSize` 对齐磁盘占用口径。
- 可选：drive-root 场景下的"可用空间"合成节点（`shutil.disk_usage`），只在扫描根就是挂载点/盘符时出现。
- **验收标准**：过滤框输入即时缩小可见矩形范围、网络面板确认没有新请求打出去；同时开 5 个不同目录的 lens tab，终端/git tab 的响应速度无可感知下降；在真实 Windows 执行端上扫一个含 junction 的目录，得到正确 treemap、无死循环无重复计数；扫描盘符根目录时能看到一块独立的"可用空间"矩形。

---

## 决策点（已拍板）

1. **传输层**：轮询快照（B.2）。第一版曾以"没有现成流式通道"为由推荐轮询，被质疑后重新调查：流式通道确实存在（chat_v2 的 `tool_result_chunk`、上传进度都走它），但全部绑定在"一次 conversation/run 范围内已经开着的 HTTP 请求"上，磁盘透镜是无会话的 UI 直触发任务，接不进去；唯一连接独立于会话的 inbox SSE 只是个用户级小状态提醒通道，接大体量结构化数据要新建一层目前不存在的路由/记账基础设施。轮询快照维持推荐，且额外确认它正是 Cocoder 自己现有代码（`CocoderFileView.jsx`/`useCocoderDeviceList.js`）已经在用的同款心智，不是退而求其次。M3 留了一个可选加强项：inbox SSE 发不带数据的"该刷新了"提示信号，降低平均延迟，数据本体仍走轮询。
2. **执行端实现**：纯 Python `os.scandir`，一开始就跨平台，不做 Unix/Windows 双实现（B.7）。✅
3. **删除走轻量同步路径**，不复用 `local_delete` 的云端安全复核链路（B.6）。✅
4. **渲染用 div+CSS**，不用 Canvas（C.2）。✅
5. **能力位**：新开 `executor.files.disk_scan`；删除复用已声明但闲置的 `executor.files.delete`（是否顺手把 `local_delete` 也接上这个位，算独立的代码卫生问题，不强制耦合进本次范围）。✅

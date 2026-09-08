# Sub Agent 编排统一方案:CLI 异步化 + Flops 对话型

> 状态:实施中。本文件是实现清单与跟踪表,非分析文档。
> 最后更新:2026-08-24

## 目标

把「Flops 对话本身」也做成一种可被编排的 sub agent,并给现有本地 CLI sub agent(claude/cursor)加上**异步开启**与**结果关注度**能力。核心是把两类执行体统一到一条「异步回收总线」上,由 `track` 参数控制。

## track 语义(必填,无默认)

`subagent_start` 的 `track` 为 **required**,由 agent 每次显式指定。按 `kind` 校验取值:

| kind | 允许的 track | 说明 |
|---|---|---|
| `claude` / `cursor`(本地 CLI 型) | `sync` / `notify` / `none` | sync=阻塞等结果(现有行为,零回归) |
| `flops`(云端对话型) | `notify` / `none` | 暂不支持 sync(阻塞等云端 run 风险高,后续按实测再定) |

| track | 执行 | 返回时机 | 完成信号 | 结果获取 |
|---|---|---|---|---|
| `sync` | 阻塞 | 执行体跑完才返回 | 无需(结果即工具返回) | 工具返回值内联 |
| `notify` | 异步 spawn | 立即返回 session 句柄 | 完成→push 事件到 spawner 对话,唤醒它 | isMeta 通知 + 主动查 |
| `none` | 异步 spawn | 立即返回 session 句柄 | 不推送(fire-and-forget) | 仅 `subagent_get_session`/`find_sessions` 主动查 |

## 对等引用模型

sub agent 对话 = 普通对话,只带记录 `spawner_conversation_id + track + session 视图`,**仅用于 notify 定向回收信号**,不做父子树、不限递归、不做权限控制。两个对话可互为 spawner。递归不限深度,但加**幂等去重安全垫**(同 spawner+prompt 短窗口不重复 spawn)防自激死循环。

## 异步回收总线(复用现有 executor 链路)

```
[执行体跑完] → push_pending_task_event(spawner_conv, payload)   [store.py]
            → _maybe_spawn_background_run_for_task(spawner_conv) [server.py]
            → spawner 对话被唤醒 → drain 成 isMeta → 主 agent 看到"子任务完成"
```

## 实现清单 S1–S8

依赖图:
```
S1 契约+数据模型 ─┬─▶ S3A CLI异步(执行端) ─▶ S3B task_finished按track回收 ─┐
S2 会话注册表    ─┤                                                        ├─▶ S7 isMeta渲染 ─▶ S8 前端
                └─▶ S4B spawn_flops helper ─▶ S5B 完成hook ─▶ S6 四工具分派 ─┘
```
S1+S2 地基先行;A 线(S3A→S3B)与 B 线(S4B→S5B→S6)可并行;S7 依赖 S3B+S5B;S8 依赖 S7。

### S1 契约与数据模型【服务器】
- 1.1 `backend/agent/tool_system/tool_defs.py` `subagent_start`:加 `track`(required,enum);`agent_type` 加 `flops`;按 kind 校验 track。
- 1.2 同文件 `subagent_continue/find_sessions/get_session` 的 `agent_type` 加 `flops`。
- 1.3 `backend/agent/tool_system/tool_routing.py` `SUBAGENT_TYPES` 加 `flops`(requires_executor=False, server_side=True)。
- 1.4 `backend/agent/tool_system/subagent/meta.py` 文案更新 track 三档 + flops 型说明。
- 验收:import 通过;缺 track 被拒;kind=flops+track=sync 被拒;agent_type=flops 能进分派。

### S2 统一会话注册表【服务器】
- 2.1 `backend/agent/conversation_system/store.py`:`upsert_subagent_session/get_subagent_session/list_subagent_sessions`;key `subagent_session:{user}:{sid}` JSON。
- 2.2 `server.py` 旧 `subagent_session_device` 旁写新表,读优先新表回退旧表。
- 验收:往返一致;按 status 过滤。

### S3A CLI 后台 spawn【执行端 FlopsDesktop】
- 3A.0 **先做 session_id 时序小验证**(最高风险)。
- 3A.1 `runtime_service.py` `run_claude_agent/run_cursor_agent` 支持 `background=true`,走 `bg_task_registry.register`,立即返回。
- 3A.2 `bg_task_registry.py` `task_started` 带 `session_id`+`kind:"subagent"`。
- 3A.3 `task_finished` 带 `pending_question/interrupted_for_question/session_id`。
- 3A.4 工具分派透传 `background`。
- 验收:本地后台跑、log 持续写、task_finished 带 session_id。

### S3B task_finished 按 track 回收【服务器】
- 3B.1 `executor_tool_prep.py` `_subagent_translate_to_executor` 透传 `background = track!="sync"`。
- 3B.2 subagent_start 返回处理:异步档立即返回句柄 + upsert 注册表。
- 3B.3 `server.py` task_finished:按 track 决定推不推 spawner。
- 验收:notify 唤醒 spawner;none 不唤醒但可查。

### S4B spawn_flops_subagent helper【服务器】
- 4B.1 `server.py` 新增 helper:create_empty_conversation + push + self-call chat_stream + upsert。
- 4B.2 child 对话默认非加密(TODO 标记加密开关)。
- 验收:新对话自主起 run 跑完、尾部 assistant 有结果。

### S5B 完成 hook 回收【服务器】
- 5B.1 `server.py` run 收尾钩子:notify→push spawner;更新注册表状态。
- 5B.2 none:只更状态不推。
- 验收:notify 唤醒 spawner;对等 spawn 无死循环。

### S6 四工具跨 kind 分派【服务器】
- 6.1 subagent 工具入口按 agent_type 分流(flops vs CLI)。
- 6.2 continue 桥接:flops 走 push 消息+drain run。
- 6.3 get_session:flops 返回子对话尾消息+run status。
- 验收:flops 走完 start→get→continue;CLI 不回归。

### S7 isMeta 完成渲染【服务器】
- 7.1 `task_events.py` 识别 `kind:"subagent_done"` 渲染专用文案。
- 验收:spawner 历史里完成消息可读带 session_id。

### S8 前端展示【前端 flops-chat-ui,须 yarn build】
- 8.1 subagent 结果卡 + registry.js 接线。
- 8.2 inbox running 指示覆盖 flops 子对话。
- 验收:build 后异步卡显示 session+track。

## 归属速查
- 服务器:S1 S2 S3B S4B S5B S6 S7
- 执行端(FlopsDesktop,需发 core 版):S3A
- 前端(flops-chat-ui,yarn build):S8

## 风险与回滚
1. **CLI session_id 时序(最高)**:异步返回时会话 ID 可能未写盘。缓解=task_started 带 session_id;回退=先返回 task_id,get_session 时反查。S3A 先验证。
2. **track=sync 零回归**:sync 路径不碰现有同步链,显式分流。
3. **对等递归自激**:notify×notify 理论可自激;门禁(空闲+队列非空)自然收敛 + 幂等去重安全垫。
4. **flops+sync 阻塞**:已决定 flops 暂不支持 sync,规避。
5. **回滚**:每步独立提交;S1 schema 是总开关;执行端单独发版。

## S9:加密 flops 子对话(child_K_conv 存父 meta 加密字段)

### 设计(用户拍板方向)
- **不用嵌套 blob**。spawn 加密 child 时服务器生成随机 `child_K_conv`,把它**存进 spawner 对话 meta 的加密白名单字段**(受 spawner K_conv 保护 → 服务器 at-rest 解不开 → 零知识保住;客户端解父对话时顺带解出)。
- 多子:spawner meta 存一个加密字段 `subagent_children`(JSON map `{child_id: b64(child_K_conv)}`),用 spawner K_conv 加密(手动 aes_gcm,读改写)。
- child meta 明文路由字段:`encrypted=true` + `k_conv_source="parent_meta"` + `k_conv_parent=<spawner_id>`;**无 k_conv_blob**。标题存 `title_ciphertext`(child_K_conv 加密),首条委托存 `content_ciphertext`,均服务端用 child_K_conv 直接 aes_gcm 造。
- child run 驱动:服务端自持 child_K_conv → `encrypt_with_transport_pub` 包成 wire 传给 `_spawn_send_queue_drain_run`(既有 wire 解包路径)。
- **降级策略**:spawner **非加密** → child 也**非加密**(非加密父 meta 存 key = 无保护,无意义)。加密只在加密 spawner 下生效;非加密路径零回归。
- get_session / continue:在 spawner 活跃 run 内被调 → 有 ambient spawner K_conv → 解 spawner meta 的 map 取 child_K_conv → 解 child 消息 / 驱动续跑。
- **加密 child 的 subagent_done 不带 summary**(避免把 child 明文摘要塞进 spawner 的明文 pending_task_events 队列泄漏);notify 文案改「已完成,用 subagent_get_session 查看」。

### 服务端实现清单
| # | 文件·函数 | 改什么 |
|---|---|---|
| S9.1 | `flops_agent/crypto/transport.py` | 加 `encrypt_with_transport_pub(bytes)->bytes`(RSA-OAEP-SHA256 公钥包,与 decrypt 对称) |
| S9.2 | `server.py` 新增 helper | `_wrap_kconv_wire(kconv)->b64`;`_read_spawner_child_kconv(uid,spawner,child)`;`_store_child_kconv_in_spawner(uid,spawner,child,kconv)`(读改写加密 map) |
| S9.3 | `server.py` `_spawn_flops_subagent` | 检测 ambient spawner K_conv → 加密 child 路径:生成 child_K_conv、child meta 密文化、存父 map、首条 content_ciphertext、wire 驱动;否则原非加密路径 |
| S9.4 | `server.py` `_execute_flops_subagent` continue/get_session | 加密 child:取 child_K_conv(父 map)→ 续跑 wire / 解 child 尾条 |
| S9.5 | `server.py` `_flops_subagent_finalize` | 加密 child:summary 留空、notify 文案改;非加密不变 |

### 客户端实现清单(Web/Desktop 同款文件、Mobile 待定位)
| # | 文件·函数 | 改什么 |
|---|---|---|
| S9.6 | `flops-chat-ui/crypto/incoming.js` `decryptIncomingConvIfNeeded` | `k_conv_source==='parent_meta'` 分支:取父对话 K_conv(经 options.getParentKConv(parentId) 或递归)→ 从父 meta 解出的 `subagent_children[convId]` → base64 → child_K_conv → 缓存 |
| S9.7 | `flops-chat-ui/crypto/conv.js` | 加密 meta 字段解密白名单加 `subagent_children`(父对话打开时解出 map);导出按需 helper |
| S9.8 | host(Chat.jsx 等) | 提供 `getParentKConv` lookup(拿父 conv 的 k_conv_blob 用 K_user 解);build |

与嵌套 blob 方案的改动量差异:**基本相同**(客户端都要「按父对话取 key」);差别是 key 存放处(父 meta 字段 vs child blob),父 meta 方案复用 title 加密先例、child 无新 blob 格式。

### 零知识/安全评审要点
- child_K_conv 在 spawner meta 的**加密字段**(spawner K_conv 保护)→ Redis 脱库 / 进程非活跃时服务器解不开;透明窗口(spawn 时刻 + child run 期间服务器短暂持 child_K_conv)与普通加密对话跑时同档。✅ ZK 保住。
- **删父对话依赖**:父删 → child_K_conv 丢 → child 永久解不开。策略候选:①禁删有加密子的父;②客户端首次访问 child 时用 K_user 直接重包一份独立 `k_conv_blob`「升级 direct」切断依赖(自愈,推荐但排后)。当前先禁删/警告。
- 加密 child 的 subagent_done 不带 summary(见上),避免明文泄漏。
- 门禁:仅加密 spawner 触发;非加密全路径不变(零回归)。

## S10:授权解密桥(agent 访问非本对话 sub agent 数据)——设计概要(先设计不实现)
- **场景**:某对话 A 的 agent 想读一个不归属它的 sub agent 对话 D 的内容(D 的 key 不在 A 可达的密钥链上)。
- **形态**:新工具 `request_conversation_access(target_conversation_id, reason)` → 服务端发一条**授权请求事件**(inbox SSE `conversation_access_request`)给用户在线客户端 → 客户端弹窗「Agent 想读对话 D 用于 X,是否授权」→ 用户点同意 → 客户端用 K_user 解出 D 的 K_conv、把 D 的所需数据(或 D 的 K_conv 经 transport.pub 包成 wire)回传服务端 → 服务端把数据交给 A 的 agent,agent「酌情存入」自己对话 meta(如 A 的加密字段)供后续复用。
- **加密上下文**:回传走 transport wire(D 的 K_conv 一次性)或直接回传解好的明文片段(HTTPS+短 TTL);A 存入自己 meta 时用 A 的 K_conv 加密。
- **安全边界**:①每次授权针对具体 target + reason,默认**一次性**;②可选「持续授权」写一条 grant 记录(A→D,可撤销);③撤销 = 删 grant + A 已存入的副本由 A 自行 GC。④审计:授权请求/同意入 log。
- **依赖**:客户端弹窗 UI + 一个回传端点;排在 S9 之后(S10)。

## 进展记录
- **S1 完成(2026-08-24)**:`tool_defs.py` subagent_start 加 `track`(required)+ agent_type 加 `flops`,其余三工具 enum 同步;`tool_routing.py` 加 `SUBAGENT_TYPES["flops"]`(requires_executor=False/server_side/tracks=(notify,none))+ `validate_subagent_track`(按 kind 校验)+ `SUBAGENT_TRACKS`;`server.py` `_execute_via_executor` 顶部接入 track 校验 + flops 分流到 `_execute_flops_subagent`(当前为桩);`subagent/meta.py` 文案更新。验收:8 例 track 校验全 PASS(缺 track/flops+sync/非法值均被拒)。
- **S2 完成(2026-08-24)**:`store.py` 加统一会话注册表 `upsert_/get_/list_subagent_sessions` + key `subagent_session:{u}:{sid}` + 索引 `subagent_sessions:{u}`(30d TTL);`server.py` CLI 型 start/continue 成功后旁写新表,`_subagent_session_device` 读优先新表回退旧键。验收:内存 redis 桩 CRUD/浅合并/按 kind·status·running·spawner 过滤全 PASS。
- **S4B 完成(2026-08-24)**:`server.py` 新增 `_spawn_flops_subagent`(create_empty_conversation 建 child + sadd 会话索引 + push_send_queue_item 注入委托首条 + upsert 注册表 + create_task 起 `_spawn_send_queue_drain_run` 不阻塞);child 默认非加密(TODO 加密);60s 幂等去重(flops_subagent_spawn_dedup:{u}:{sha1(spawner+prompt)})。
- **S6 完成(2026-08-24)**:`_execute_flops_subagent` 桩替换为真实分派——start→spawn helper;continue→push_send_queue_item+起 drain run;find_sessions→list_subagent_sessions(kind=flops);get_session→读 child 尾条 assistant+run 活跃态;stop→标 archived。
- **S5B 完成(2026-08-24)**:`_on_session_run_cleared` 加 create_task(`_flops_subagent_finalize`);finalize 读 child meta 判 subagent_kind==flops+spawner,守卫(待发非空/仍有活跃 run→跳过),更新注册表 status=done+result_summary(末条 assistant),track=notify→push_pending_task_event(subagent_done)到 spawner+`_maybe_spawn_background_run_for_task` 唤醒;none→只更状态。spawner 加密态 wire 传递标 TODO。
- **S7 完成(2026-08-24)**:`task_events.py` `_format_task_event_as_meta_user_content` 加 kind==subagent_done 分支 → `_format_subagent_done_as_meta_user_content`(【子 agent 完成·Flops 对话】+ 标题/session_id/结论摘要 + 指引 get_session/continue)。
- **B 线验证**:py_compile 全绿;3 个 `server:app --reload` 实例(9994/9993/9002)热加载后 /api/health·/docs 均 200(import 干净);存储层数据流单测全 PASS(spawn/dedup/未完成守卫/finalize-notify 推 spawner/finalize-none 不推/find_sessions 过滤);S7 formatter 单测 PASS。**未做**:真实 LLM 端到端 live run(需鉴权测试对话)。
- **加密 spawner 唤醒适配 完成(2026-08-24)**:方案=spawn/continue 时(spawner 活跃)抓 ambient K_conv 寄存 kernel keystash(`kconv:sa:{child}`,内核 keyring 不落盘 TTL 1h)→ finalize(notify、spawner 加密)`keystash.take` 回来 set 进 contextvar → `_maybe_spawn_background_run_for_task(reuse_ambient_keys=True)` 经 internal_key_reuse 免 wire 唤醒。改动:`_maybe_spawn_background_run_for_task` 加 `reuse_ambient_keys` 参数(镜像 `_spawn_send_queue_drain_run`);新增 `_stash_/_evict_spawner_keys_for_subagent` helper;spawn/continue 寄存、finalize take 唤醒(clear token 还原)、stop evict。**现状澄清**:加密 spawner 本就收到 subagent_done 事件(明文 LIST 与加密无关),缺的只是自动唤醒。**安全权衡**:spawner K_conv 在内核 keyring 多驻留 child 生命期(≤1h),仍在既有威胁模型内(内核内存/同UID/不落盘/TTL),take 消费即删压到最小;超 TTL/keystash 不可用→降级回"事件入队下次可见"不丢。验证:keystash put/peek/take/evict + crypto_context set/get/clear + 寄存逻辑单测全 PASS;3 服务器热加载 import 干净;**未做**:加密对话真实端到端 live。
- **flops child 加密 TODO 结论**:**不做**。服务器造不出加密 child(需 K_user 包 K_conv,服务器零知识没 K_user)。child 保持非加密;代价=child 内容服务端明文存储+出现在会话列表(隐私面),记为独立产品决策。
- **S3B 完成(2026-08-24)**:task_finished 按 track 回收(服务器侧)。
  - `store.py` 加 `subagent_task:{u}:{task_id}` 关联(set/get/del,7d TTL,与 task_finished_dedup 对齐)。
  - `tool_routing.py` translate:`track∈{notify,none}`→exec_args 带 `background=true`;sync 不带(原阻塞路径)。旧执行端不识别 background 会同步返回(无 task_id),服务端据「结果有无 task_id」判定实际是否异步,不盲信 track。
  - `_execute_via_executor` CLI 分派后:结果有 task_id 且 track 异步→记 `subagent_task` 关联 + 寄存 spawner K_conv(键=task_id) + 注册表 status=running+task_id;否则 status=done。
  - `ws_executor` task_finished:查 `subagent_task` 关联→是 subagent 则 `_subagent_cli_task_finished_push`(更注册表 done/failed + notify 推 subagent_done)、不走通用【后台任务完成】注入;唤醒 gate:notify→`_wake_spawner_for_subagent`(加密走事件 wire 优先、否则 keystash by task_id)、none→不唤醒+evict 寄存键;关联消费即 del。非 subagent 走原通用路径不变。
  - 抽共享 `_wake_spawner_for_subagent(stash_handle, k_conv_wire?)`,flops finalize 与 CLI 复用;flops finalize 重构为调它。
  - S7 formatter 改多态:按 `subagent_kind`(flops/claude/cursor)渲染标题标签与 get_session/continue 的 agent_type,加 failed 状态行。
  - **待对齐 S3A**:①执行端异步 spawn 需在结果里回 `task_id`(服务端据此判异步);②task_finished 需带 `conversation_id`(=spawner)+可选 `k_conv_wire`(带了则优先,免 keystash);③session_id 时序(S3A 定)。均已按「task_id 为主键」设计,S3A 定稿后核对字段名即可。
  - 验证:py_compile 全绿;3 服务器热加载 200;translate background 透传/store 关联 set-get-del/task_finished 分流决策(notify 推+唤醒·none 只更状态·非subagent 通用)/S7 多态渲染(claude·flops·cursor·failed) 单测全 PASS。**未做**:真实异步 CLI 端到端(依赖 S3A 落地执行端)。
- S3A.0 session_id 时序实测结论(2026-08-24,claude CLI 2.1.239 / Windows 11)**:**stdout 是最早且最可靠来源**——stream-json 首行 `system/init` 就带 `session_id`,spawn 后约 **2.15s** 到达(两次独立实测 2.146s / 2.150s);`~/.claude/projects/<enc-cwd>/<sid>.jsonl` 落盘约 **2.26s**(比 stdout 晚 ~0.11s)。故**不需要退回纯 task_id 方案**,采用「有界等待 stdout 首行」:默认等 20s(可用 `session_id_wait_seconds` 覆盖,0=不等),实测 ~2.2s 即返回;等不到也不阻塞,先只回 task_id,session_id 稍后经 `update_task_fields`+重发 `task_started` 补挂(服务端 SADD 幂等)。附带发现:`claude_encode_cwd` 的 `re.sub(r"[/.]", "-", s)` 在 Windows 上不映射 `\` 与 `:`,真实目录名是 `C--Users-...`——本次未改(不在 S3A 路径上,后台档 session_id 走 stdout 不依赖它),记为待修。
- **S3A 完成(2026-08-24)**:`bg_task_registry.py` 加 `kind`/`extra`/`finalize_hook` 三参(register)、`update_task_fields(reemit_started=)`、`_subagent_fields()` 让 task_started/task_finished 在 kind==subagent 时额外带 `subagent_kind/session_id/agent_cwd/prompt_preview/model/result_text/pending_question/interrupted_for_question/agent_ok`,`_watch_proc` 在发 task_finished 前跑 finalize_hook 定稿;`runtime_service.py` 新增 `_run_agent_background()`(claude/cursor 共用,按 `<kind>_` 命名约定取 cli 模块函数)——同一条 `run_via_user_shell(background=True)` launcher、reader 边读边写 `~/.flops/tasks/<tid>.log` 边喂增量解析器,进程 adopt 进 registry,watchdog 线程接管前台 while 的空闲/总时长超时与 AskUserQuestion 打断;`run_claude_agent`/`run_cursor_agent` 顶部加 `background` 分支(sync 路径一行不碰);`_run_local_tool_task` 给两个 agent 工具的 background 档透传 `_conversation_id`;能力表加 `executor.subagent.background`(服务端据此才下发 background=true,老执行端自动退回同步档)。抽出 `_claude_agent_env()` 复用。
- **S3A 验收(真机 claude CLI 端到端,18/18 PASS)**:`python_core/tests/_manual_subagent_bg_probe.py`。①返回耗时 3.06s(agent 实际跑 6s)=未阻塞;②返回带 `task_id` + `session_id`;③注册表 status=running / kind=subagent / subagent_kind=claude;④`task_started` 发 2 条(register 时无 sid → 拿到 sid 后重发带 sid);⑤`task_finished` 带 `conversation_id=spawner` / `task_id` / `session_id` / `kind=subagent` / `model` / `result_text`(结论摘要) / `agent_ok`;⑥会话开跑即落 `.flops/claude_sessions.jsonl`(find_sessions 立刻可见)。**sync 零回归实测**:同 prompt 同步档阻塞 9.11s、返回内联 stdout/agent_blocks/session_id,行为不变。
- **S3B 三个对齐点执行端已就绪**:①异步返回必带 `task_id`(+ 尽量带 `session_id`,拿不到时回 `session_id_pending:true`);②`task_finished` 带 `conversation_id`(=spawner,经 `_conversation_id` 私字段从 task 上下文透传)+ 既有 `k_conv_wire`(registry 的 wire_provider 原样复用,加密对话免 keystash);③`session_id` 随 `task_started` 带回(拿到即重发)。**服务端仍待做**:`_subagent_translate_to_executor` 的 passthrough 加 `background = track!="sync"`(需先查 `executor.subagent.background` 能力)、subagent_start 异步返回处理、task_finished 按 track 决定推不推 spawner。
- **S8 完成(2026-08-24)**:前端两处。①**track 标注**——`flops-chat-ui/ToolBlock/registry.js` 抽 `subagentArgs()`,把 `arguments.track` 作为 prop 传给卡片(并给 SUBAGENT_LABELS/SubagentMetaCard 补 `flops` 标签);`cards/CursorAgentCard.jsx` 新增 `TRACK_BADGE` 三档头部徽章(同步 / 异步·通知 / 异步·不追踪,悬停给全解释),异步档返回无正文时不再显示"暂无输出"而是渲染 `result.note`(`.cursor-agent-reply-async`),session_id 未到时会话徽章退化成「后台任务:<tid8>」。②**子 agent 完成 isMeta 卡**——`src/components/TaskEventCard.jsx` 加 `kind==="subagent_done"` 分支:标题「子 agent 完成 · <Flops 对话|Claude Code|Cursor>」(按 `subagent_kind`),desc=它接的活(`title`/`prompt_preview`),右侧摘要=会话短号+耗时,展开区字段组(子 agent/session_id/task_id/模型/cwd/log/device_id/完成时间)+「它的结论」块(`summary` 或 CLI 的 `result_text`)+ 指引(`subagent_get_session`/`subagent_continue`);`agent_ok===false` 计入 failed;有结论时不再摆原始 stream-json 的 log 尾部。CSS 加 `.cursor-agent-track-badge`(chat-ui.css)与 `.task-event-conclusion`(app.css / Chat.css)——扁平、灰蓝白黑、无渐变发光,深色态同步。**FlopsWeb 同构部分同改**:`FlopsWeb/src/components/TaskEventCard.jsx`(该文件与 Desktop 版并非逐字相同,Web 侧多一套 browser_wait 分支,已按其结构分别插入)+ `FlopsWeb/src/pages/Chat.css`;`flops-chat-ui` 是同一个子模块(两处 checkout 同为 6e819b9),**只在 FlopsDesktop/src/flops-chat-ui 改了一份**,一次子模块提交 + 两个上层指针 bump 即覆盖两端。
- **S8 验收**:FlopsDesktop `yarn install` 后 `webpack --mode development` **compiled successfully**(66s,零 error/warning);5 个改动的 JSX/JS 文件经 @babel/preset-react 单独解析全 OK。真实视觉效果留给用户 dev 看。
- **S9 服务端完成 + 三端客户端已改(2026-08-24)**:加密 flops 子对话(child_K_conv 存父 meta 加密字段,不用嵌套 blob)。
  - 服务端:`flops_agent/crypto/transport.py` 加 `encrypt_with_transport_pub`(+ flops_agent.crypto shim / __all__);`server.py` 加 helper `_wrap_kconv_wire` / `_enc_field_ct` / `_dec_field_ct` / `_read_spawner_children_map` / `_store_child_kconv_in_spawner` / `_read_spawner_child_kconv` / `_get_encrypted_child_kconv`;`_spawn_flops_subagent` 加密 child 路径(随机 child_K_conv、meta 明文路由字段 encrypted+k_conv_source=parent_meta+k_conv_parent、title_ciphertext、存父加密 map `subagent_children`、首条 content_ciphertext、`_wrap_kconv_wire` 驱动;**降级**:非加密 spawner→非加密 child);continue/get_session 从父 map 取 child_K_conv(ambient 父 K_conv)密文化续跑/解末条;finalize 加密 child 略去明文 summary/title;注册表 prompt_preview/title 加密时留空(防 Redis at-rest 泄漏);S7 formatter 加 encrypted 提示分支。
  - 客户端(3 端):Web/Desktop `flops-chat-ui/crypto/conv.js` 加 `decryptSubagentChildrenIntoCache`、`crypto/incoming.js` 加 `getParentConvData` 选项 + `k_conv_source==='parent_meta'` 分支 + 解父时预缓存子 key(Web↔Desktop 两文件同步 identical);Mobile `lib/srp.ts` 加同名函数、`api.ts` 解密条件放宽为「有 k_conv_blob 或缓存命中」+ 解父预缓存。**host 待接**:提供 `getParentConvData(parentId)` lookup(Chat.jsx 等)+ 处理新 lockedReason `need_parent`。
  - 零知识:child_K_conv 只在**父对话加密字段**(父 K_conv 保护)→ 服务器 at-rest 解不开;透明窗口=spawn 时刻 + child run 期间,与普通加密对话同档。
  - 验证:py_compile 全绿、3 服务器热加载 200;服务端 crypto 全链路单测 PASS(transport wrap/unwrap 往返、加密 map 存父/取回、客户端链路模拟 spawner_K_conv→map→child_K_conv→解 title/首条、隔离性、patch 存 sentinel);客户端 3 端语法校验通过(Web/Desktop node --check ESM、Mobile esbuild TS)。**未做**:真加密对话端到端 live(需 build 三端 + host 接 getParentConvData)、安全评审、删父自愈(升级 direct)。
- **S10 授权解密桥**:仅设计(见上 S10 节),未实现。
- **S9 删父自愈 完成(2026-08-24)**:两层。①主自愈=客户端「升级 direct」:child 首次被解出后,客户端用 K_user 重包 `k_conv_blob=AES-GCM(child_K_conv,K_user)` POST `/api/conversations/{id}/upgrade_encrypted_kconv` → 服务端存 blob + 翻 `k_conv_source=direct` + 清 `k_conv_parent` + 从父索引 SREM;此后 child 独立、父删不影响。②兜底=删父护栏:`store.py` 加明文反向索引 `subagent_enc_children:{u}:{parent}`(spawn SADD、升级/删 SREM),`list_unupgraded_encrypted_children` 惰性核验(已升级/已删自清);`delete_conversation` 加 `request` 参 + 护栏:有未升级加密 child 且非 `?cascade=true` → 409 列表拦截,cascade → 级联删;删父/删子都清索引。改动:`store.py`(索引 3 helper)、`server.py`(upgrade 端点 + 删护栏 + spawn SADD)、三端(`conv.js`/`srp.ts` 加 `wrapKConvBlobForUser`、`incoming.js` 加 `onUpgradeChildKConv` 回调触发升级、Mobile `api.ts` 直接 POST 升级)。**host 待接**:Web/Desktop 需把 `onUpgradeChildKConv(convId,blobB64)` 接到「POST upgrade 端点」(Mobile 已内建)。验证:服务端索引/护栏 4 例单测 PASS、py_compile+3 服务器 200;三端语法校验通过。
- **S9 安全评审 完成(2026-08-24)**:见下「## S9 安全评审报告」小节。
- **S9 修正版(工作包1) 完成(2026-08-24)**:child=普通加密对话 + 父镜像永久并存(两通道)。①`_get_encrypted_child_kconv` 判据从 `k_conv_source=="parent_meta"` 改为「有 `k_conv_parent`」→ 与 direct 正交,父 agent 永久可读(修核心 bug:原来客户端一 mint 父就读不到);②升级端点去掉 `remove_fields=["k_conv_parent"]`,保留父镜像指针,source pending→direct,幂等;③删父护栏天然收窄(仅拦无 k_conv_blob 的未 mint child);④eager-mint SSE `subagent_child_spawned`(spawn 后提示在线客户端尽快 mint,窗口趋零);⑤客户端零改(有 blob 走直解、无 blob 走父 detour+mint)。验证:镜像判据 4/4 PASS(核心:已 direct 后父仍可读)、py_compile、3 服务器 200。
- **工作包2 完成(2026-08-24)**:list_conversations + 自有 child 免授权读(档 A)。`tool_defs.py` 两 schema;`__init__.py` register_tool 到 `/tools/subagent`(纯服务端非 executor 路由);`server.py` `_read_conversation_with_kconv`(读外部对话核心 helper,瞬态解密不动 contextvar)+ `_u_list_conversations`(列全部对话、加密标题隐藏、标记自有子)+ `_u_request_conversation_access`(档A-1 明文自有直读/档A-2 自有加密子对话经父镜像读/档B);`subagent/meta.py` 文案。验证:注册机制自检 + handler 端到端(档A-2 父 run 内读自有加密子内容+标题、档B needs_authorization、list 隐藏加密标题)全 PASS。
- **工作包3 完成(服务端;客户端 host 待接)(2026-08-24)**:档 B 授权解密桥(复用异步回收总线,非同步挂起——等价、低风险)。`server.py` `_u_request_conversation_access` 档 B:先查 keystash 授权凭据(`kconv:access:{A}:{D}`)命中即一次性读;未授权→登记 `conv_access_req:{u}:{req_id}` + 发 SSE `conversation_access_request` + 返回 pending。新端点 `POST /api/conversations/{cid}/access/decision`:approve 带 D 的 `target_k_conv_wire`→`decrypt_with_transport_priv` unwrap→`keystash.put` 暂存(内核内存不落盘,600s,一次性)+ 注入 `conversation_access_result` isMeta 唤醒发起方(可选 `requester_k_conv_wire` 唤醒加密发起方);reject 注入被拒 isMeta。`task_events.py` 加该 isMeta 渲染(approved 指引再次调用工具/rejected 别再试)。核心 `read_external_conversation` = 复用工作包2 的 `_read_conversation_with_kconv`(显式传 D 的 key 瞬态解,不入全局 contextvar)。**零知识**:服务端不持久持钥,D 的 K_conv 仅内核 keyring 暂存 600s 一次性即弃。验证:授权桥全流程 5/5 PASS(wire unwrap+暂存/授权后读到 D 内容/一次性 take 即弃/未授权保持 pending/isMeta 渲染)。**客户端待接(host UI,crypto 原语三端已备)**:监听 SSE `conversation_access_request`→授权弹窗(镜像安全审核卡)→同意时 `deriveKConvFromBlob(D.k_conv_blob,K_user)`→`wrapKConvForWire`→POST access/decision(带 target + 可选 requester wire)。

## S9 安全评审报告

对象:加密 flops 子对话全链路(spawn 服务端 + child_K_conv 存父 meta 加密字段 + 三端客户端解密 + keystash 唤醒 + 删父自愈)。

### 1. 威胁模型对齐(docs/ENCRYPTION.md 分级)
- T1 拖库 Redis：child 消息/标题=密文(child_K_conv),child_K_conv 只在**父 meta 加密字段**(父 K_conv 加密),父 K_conv 又是 `AES-GCM(·,K_user)`——**纯拖库解不开**(缺 K_user)。✅ 与普通加密对话同级。
- T2 攻破运行进程：spawn 时刻 + child run 期间进程内存短暂持 child_K_conv(与任何加密对话跑时同档);keystash 里父 K_conv 驻留至 child 完成(≤1h)。属既有威胁模型 #6，未扩大边界。
- T3/T4(steven.key / transport.priv)：child_K_conv **从不**用 transport.pub 落库(只有 wire 传输态用一次即弃),故 transport.priv 泄露只危及「截获的 wire 历史里的 child_K_conv」,与普通对话同。steven.key 全恢复不受影响。

### 2. 密钥生命周期(child_K_conv)
- 生成：`secrets.token_bytes(32)`(spawn,服务端进程内)。
- 存储(at-rest)：**唯一持久副本** = 父 meta `subagent_children_ciphertext = AES-GCM(map, 父K_conv)`(升级后新增一份 `AES-GCM(child_K_conv, K_user)` 独立 blob)。绝不明文落库。
- 使用：驱动 child run 经 transport wire → contextvar → run 结束 `clear_active_kconv`;get_session/continue 经父 map 现解现用。
- 销毁：run 结束清 contextvar;keystash `take` 消费即删;升级后父副本失去意义(可留 stale,不泄漏);child 删除 → 副本随父 map 项失效。

### 3. at-rest / 传输保护
- at-rest：child 消息 content_ciphertext、标题 title_ciphertext、首条 content_ciphertext、child_K_conv(父 map)全密文;明文只有路由字段 `encrypted/k_conv_source/k_conv_parent`(不敏感)。
- 传输：driving wire=RSA-OAEP(transport.pub),HTTPS 之上再一层;SSE chunk 走既有 sse_crypto。
- **关键防泄漏**:加密 child 的 `subagent_done` 事件**不带明文 summary/title**(否则会落进 spawner 的明文 `pending_task_events` 队列);注册表 prompt_preview/title 加密时留空。

### 4. 零知识评估(逐环节)
- 服务端**永不持有 K_user**;child_K_conv 的持久态需父 K_conv←K_user 才能解 → 服务端 at-rest 无法自解 child。✅ ZK 保持。
- 唯一「服务端短暂明文持钥」窗口=spawn+run 期间(生成/驱动),与所有加密对话跑时一致,非新增暴露面。
- 升级 direct 由**客户端**用 K_user 重包,服务端只收 opaque blob(同 create/fork 信任模型)。

### 5. 边界场景
- **删父**:未升级 child → 护栏 409 拦截(或 cascade);已升级 child(direct)→ 不受影响。✅ 无静默孤儿。
- **换设备**:K_user 跨设备一致(KDK 确定派生)→ 新设备照样 K_user→父K_conv→map→child_K_conv。✅
- **多端并发**:child key 写父 map 是「读改写」,发生在**单个 spawner run 内**(工具调用串行,单会话单活跃 run)→ 无并发写竞争。升级端点幂等(已 direct 直接 ok)。
- **非加密 spawner**:降级为非加密 child(不产生"以为加密其实明文"的错觉;明文 child 内容本就无 ZK 承诺)。
- **递归**:child 若再 spawn 加密孙对话 → 2 层父链;客户端预缓存是单层解(每层各自 map),孙依赖 child、child 依赖父;删中间层同样受护栏保护。

### 6. 风险项 + 建议
- R1(低)：`subagent_children` map 读改写非原子——单会话单 run 已规避,但若未来放开并发 spawn 需加锁/用 per-child 独立字段。
- R2(低）：升级 blob 客户端可发垃圾 → 只砸自己该 child(自 DoS),与现有 create/fork 同风险,可接受;可选加"服务端存前 nonce 长度校验"。
- R3(中）：未升级 child 在被打开前始终依赖父;若父删走 cascade,child 数据一并丢——UX 上删父对话框应显式列出「N 个子对话将一并删除」。**建议前端接护栏 409 时给二次确认**。
- R4(低）：keystash 父 K_conv 驻留 ≤1h,child 跑超 1h → 唤醒降级为"入队待下次"(不丢)。可接受。
- R5(信息）：加密 child 会出现在会话列表(标题密文,客户端解);若用户不希望子对话可见,属产品决策,非安全问题。
- **总评**:S9 未削弱既有零知识模型,新增暴露面均落在既有威胁边界内;主要待办是**前端接线**(getParentConvData / onUpgradeChildKConv / 护栏确认)与**真机端到端 + 一次人工 crypto 复核**后再对外启用。

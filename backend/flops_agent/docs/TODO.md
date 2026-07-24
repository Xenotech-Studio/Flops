# TODO — flops_agent 待办（唯一来源）

内核演进的全部待办收在这一份。别处（ARCHITECTURE §6、sample_product 的 `# GAP:`
标记）只指向这里，不复列 —— 关一个缺口只改这一处。

分三类：**内核新增能力**（内核还没有）、**产品→内核对齐**（产品自铸了内核该有
的东西）、**文档欠账**。末尾附「非缺口」清单（确认留产品侧，记录以免误判复发）。

---

## 一、内核新增能力（内核尚缺）

### SSE 序列化 + 客户端 wire 契约　`[P0]`
内核事件是 Python 对象；「怎么变成 wire 字节」没有默认实现，每个采用者自写一遍
（Flops 的 `_sse_serialize` 上百行）。事件类型名 → wire type 的映射也各自定义，
于是 frontend 必须私下知道这套约定（同一枚硬币两面）。
- **药方**：内核给一个默认 JSON 序列化器 + 规范 wire type 表（`AgentEvent` →
  `{type, …}` + 断线重连字段名），前后端共用，产品只覆写要改的。
- **为什么优先**：每个采用者都要重写、且前后端要对齐。示例见
  `sample_product/server.py` `_sse` 与 `frontend.html`。

### 按会话取消便捷面　`[✅ 2026-07-23]`
`Runtime.stop_session(session_id, owner_id=…)` 已落地：进程内 find→stop、跨进程经
`RunStore.get_latest_run_id`（协议新增）+ `request_stop`。产品 /cancel 的强杀流程
（cancel 信号 + task.cancel + executor cancel_tool）是产品部署事实，保留。

### 按会话查活跃 run 便捷面　`[✅ 2026-07-23]`
`Runtime.active_run(session_id, owner_id=…)` 已落地（池优先 → RunStore latest+status
判活）；落盘副本内核化同日完成（`Session.active_run_field`，内核单一 owner：start
写 / 终态守卫清 / patch_meta 手术写，None=删字段）。产品遗留写者已退役：
`_chat_v2_write_active_run_meta` / `_chat_v2_clear_redis_active_run` 已删，unread 语义
与 inbox 广播迁至 `runtime.on_session_run_marked/cleared` 宿主钩子，sanitize / abort /
recovery 全部改调 `Runtime.clear_session_active_run`（reason 区分 stale/finished）。
见 `tests/test_kernel_active_run.py`。阻断语义（409）仍留产品（排队 vs 拒绝是策略）。


### Agent.compose_request / 多人设 `session.agent`　`[大，先设计]`
人设与记忆注入仍由产品 `prompts.py` 手拼进 system；`FlopsMemory.recall` 返空占位；
多人设未挂 `session.agent`（现在只有进程级 `runtime.agent`）。迁到内核
`compose_request`（人设在前记忆在后、合并单条 system）是一整场战役，动前先设计。

### 会话挂起态的持久化承载　`[✅ 2026-07-23]`
`Session.suspended_field`（Flops 映射 `pending_user_interaction` 会话 meta 字段）已
照活跃标记抓药：挂起决策点 `Runtime.mark_session_suspended`（产品两处挂起 staging
改调）/ 任意 run 正常收束守卫清除（僵尸标记自愈内建，判据用 `suspend_marker` 直接
信号）/ 续起重入经 `Runtime.clear_session_suspended`。产品独立 Redis key 降级为
过渡期只读回落 + 双清垫片（`FlopsRunner._clear_suspended_marker`）——**到期条件：旧
key TTL（7 天）窗口过后删回落与垫片**；全局 janitor 已退役（读时懒自愈保留，含
msg_count 放弃判定 —— 那是产品策略）。

### 产品 loop 外壳吞掉内核终态　`[小，词汇对齐]`
`FlopsRunner.loop()` 薄壳恒 `run.finish()`（无参=done）+ `return RunStatus.DONE`，
内核 `SUSPENDED/STOPPED` 终态被改写 —— run store 里挂起 run 记成 done，靠
`suspend_marker` 直接信号绕过（见 Runner.drive 注释）。应让外壳透传
`super().loop()` 的真实终态；动之前先核对 steward 蒸馏（现挂起轮也蒸馏，透传后
只 DONE 蒸馏 —— 行为变化要拍板）与 `_chat_v2_run_is_live` 的状态词汇。


### Session.truncate_before 语义　`[待裁定]`
「编辑后重答」现走 `truncate_after` + 就地替换正文（保留原消息 id），而非内核为此
设计的 `truncate_before`（连原消息一起丢、新内容作新贡献）。语义有差异，**可能是
有意的**（保 id 让前端引用不断）—— 需拍板是否统一到内核词汇。

### HistoryChanged 通知　`[✅ 2026-07-23]`
产品 history_revision 帧已改经内核 `notify_history_changed` 覆写下发（帧序/字节
不变）。粒度差异保留为策略：产品只广播「流式中不可见」的持久化修订（持久 seq），
内核默认的每步 revision 不适用产品 wire。


### chat 收尾落库切内核细粒度 persist（胖 save 调用面退役首步）　`[中]`
「只写变更」机制已完备在内核：细粒度 Database 协议（append/truncate/replace_message/
patch_meta）+ `sync_session` 三形态（追加/截断/**等长换尾**，2026-07-24 补齐——胖 save
的纯追加自动探测覆盖不了等长换尾，8k 条会话每轮收尾全量重写 ~8s 的根因）。产品收尾
现走胖 `save(..., unchanged_prefix_len=n-1)` 达到同等 O(1)，但那正是 §3.3 说该从协议
消失的提示参数 —— 收编步骤：`_finish_run` 的 messages 改 `self.persist()`（内核
sync_session）、meta 改 `patch_meta` 手术写。动前对齐两点：patch 无删除语义（fat SET
会传播 in-memory pop，patch 不会 —— 需盘点收尾期望删除的字段走 None 约定）、单 pipe
原子性拆两步的窗口可接受性。

### conversation ≡ session.meta 统一　`[核心 ✅ 2026-07-23；余纯词汇尾巴]`
**别名状态已全灭**：`FlopsRunner.self.conversation` 属性（57 处）与 chat 端点局部
别名 `conversation = session.meta`（11 处）全部改为直读 `session.meta`，两处绑定
赋值删除 —— conversation 不再是任何地方的**独立状态**，无从再漂移。golden 字节级
通过。剩余的 `conversation` 字样只有两类，都不是别名：
1. helper 参数名（session_ops / run_hooks / task_events / run_finalize / compress 等
   接收 meta dict 的形参）—— 随手改成 `meta` 即可，纯 cosmetic，任何时候安全做；
2. 只读 GET 端点的局部名（`hybrid_store.load_merged_conversation` 的返回 payload）
   —— 那真的是一份 conversation payload，名字甚至是对的。

---

### 存储税清扫余项（2026-07-24 审计后）　`[低中]`
四类全量读写调用点审计已收口十余处（meta-only 读 / patch 写 / prefix 声明 / 预序列化
下线程），余三件：
1. **热加载 boot 停摆 20~30s**（server.py 重量级 import + startup；LOOPLAG 实测）——
   拆 import / 延迟装配，独立战役；
2. **根 meta 体积**：attachments 已加 500 条护栏（sidecar 兜底），长期解是
   attachments/usage_runs 挪侧键（动 GET payload 组装，需前端对齐）；
3. `FlopsDatabase.load_messages` 窗口读全量物化 —— 生产暂无窗口调用方，出现时做
   SQLite LIMIT 下推，勿投机实现。

## 三、文档欠账

### 标准恢复配方
`Runtime.recover` 把枚举/断路器/调度都做了；「怎么重新起这个 run」（密钥来源、
session 重建）是部署事实，留在产品钩子里正确。但值得有一份**标准恢复配方**文档，
否则每个采用者从零推。示例见 `sample_product/server.py` `on_startup`。

---

## 附：非缺口（确认产品侧，勿内核化）

写示例照出、但**边界正确、不该内核化**的，记下来防后人误判：

- **贡献分派层**：把 HTTP 请求翻成哪种意图（新消息/重答/继续/续跑…）是产品协议。
  会话实体操作（`truncate_after` / `rewind_to_user_turn` / 标题自动命名）已是内核
  词汇，但「翻成哪种意图」留产品。
- **恢复重起跑的部署事实**：密钥来源、session 重建、以什么方式重新起跑，全在
  `Runtime.recover` 的宿主钩子里，正确。

（判据始终是：**第三方做一个不是 Flops 的 agent 会不会也需要它？** 会才进内核。）

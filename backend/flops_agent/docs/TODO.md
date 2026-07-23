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

### 按会话取消便捷面　`[小]`
只有 `run.stop()`（按 run 打断）；「这场对话当前的 run 是哪个」要产品自己
`runtime.runs.find(session_id)` 再 stop，跨进程时还要自己 session→run 映射后写
`store.request_stop`。
- **药方**：`Runtime.stop_session(session_id)` —— 进程内 find→stop、找不到经 store
  写意愿，一个入口。示例见 `sample_product/server.py` `handle_cancel`。

---

## 二、产品→内核对齐（把产品自铸的收进内核）

### Agent.compose_request / 多人设 `session.agent`　`[大，先设计]`
人设与记忆注入仍由产品 `prompts.py` 手拼进 system；`FlopsMemory.recall` 返空占位；
多人设未挂 `session.agent`（现在只有进程级 `runtime.agent`）。迁到内核
`compose_request`（人设在前记忆在后、合并单条 system）是一整场战役，动前先设计。

### Session.truncate_before 语义　`[待裁定]`
「编辑后重答」现走 `truncate_after` + 就地替换正文（保留原消息 id），而非内核为此
设计的 `truncate_before`（连原消息一起丢、新内容作新贡献）。语义有差异，**可能是
有意的**（保 id 让前端引用不断）—— 需拍板是否统一到内核词汇。

### HistoryChanged 通知　`[记录]`
产品的 history_revision 帧自发，内核的 `notify_history_changed` / `HistoryChanged`
机制未接。收益不大，记录待评估。

### conversation ≡ session.meta 统一　`[殿后，风险最大]`
端点仍有一份 `conversation` 视图别名 `session.meta`（先导别名已做，见
`__§5 装配消亡__` 第 4 步）。彻底消灭 `conversation` 这个名字、把所有 meta patch
与会话操作全改 session 词汇，动到上百个读写触点，风险最大，殿后单独打。

---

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

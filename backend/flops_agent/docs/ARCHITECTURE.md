# flops_agent 架构设计白皮书

> 本文描述 `flops_agent` 作为**服务型 agent runtime** 的对外形态与内部分层。
> 它不是开发计划，是设计依据：每个名词为什么存在、每条边界为什么划在那里。
>
> 迁移已完成——生产的 chat_stream 就跑在本文描述的实体上。历史迁移过程见 git 历史。

---

## 1. 这个包是什么

一个**服务型 agent 运行时**：产品层应用把「模型怎么调、数据存哪、工具怎么执行」配置一次，
之后每来一个用户请求，恢复出一场对话、跑一轮、把事件流接给传输层。

与「agent 库」的区别在三处，它们决定了后面所有设计：

1. **一轮执行不因客户端断开而中止。** 后台任务、长工具调用不能因为用户关了标签页就废掉。
2. **多个客户端可随时接上同一轮执行**，先补历史再追新（多设备、刷新、重连）。
3. **进程重启后能续跑**（热加载、部署滚动）。

这三条排除了「返回一个生成器、谁消费谁驱动」的形态 —— 那是 CLI 型 agent 库的做法
（如 Claude Code 的 `QueryEngine.submitMessage()`：没人迭代就不往前跑）。
我们必须是**执行与订阅分离**：执行在后台自行推进，订阅者来去自由。

### 1.1 定位：自带电池，而不只是一个循环

**这是 v2 最重要的调整。** 起初的设想是「框架只管 agent 循环，其余全归产品」，
但按一条判据重新盘点后，边界大幅左移。判据是：

> **第三方做一个不是 Flops 的 agent，会不会也需要它？会，就该在框架。**

按此，下列能力属于框架（迁移前都散在产品层，现已收进框架或经协议注入）：

| 能力 | 为什么普遍 |
|---|---|
| 供应商坑修补 | 悬空 `assistant.tool_calls` 被 400、给非视觉模型喂图片被 500、各家 `usage` 字段名不一、`reasoning_content`/`thinking`/`reasoning` 三种别名 —— **这些是在补供应商的坑，不是业务**。第三方不该再发现一遍 |
| 参数截断兜底 | 模型吐半截 JSON 是常态，拿半截参数去执行会卡死 worker。这是**安全属性** |
| 每步落库 | 跑十步、第八步崩了不该丢前七步。**正确性底线** |
| 历史变更通知 | 事件流说的是「agent 做了什么」，不等于「历史现在长什么样」。客户端需要信号去对齐 |
| 回合外输入投递（Inbox） | 用户在 agent 干活时又发一条，不接着处理就得等这轮结束再手动发。两种时机：等收束（`deliver="turn"`）/ 最近的循环间隔点插入（`"step"`）。**投递只原样 append，绝不补造 assistant 轮** —— 产品自铸续跑逻辑曾在工具步末补空 assistant 落库成永久「损坏消息」 |
| **本地执行端** | 「agent 在用户机器上干活」是 agent 框架的核心能力。ToolExecutor seam + stream_sink 抽象足够薄，传输（WS 注册/心跳/断线重放）作为部署事实注入 |
| **安全审核** | **提供了本地执行就必须自带安全层** —— 否则等于交付一个远程代码执行原语却不管防护，第三方各自造轮子，造错了就是事故。它不是本地执行的装饰，是让本地执行**可交付**的组成部分 |
| **记忆** | 「这个助手记得什么」是服务型 agent 与一次性问答的分水岭 |

留在产品层的是**具体策略**：哪些本地工具、危险命令的规则表与文案、记忆用什么
prompt 蒸馏、界面联动帧长什么样、我们的工具包 / 子 agent 协议。

一句话：**机制进框架，策略进产品**。我们踩过的坑第三方一个都躲不过，把学费变成
包的价值，正是当初那份开源计划的目标。

---

## 2. 对外名词

开发者装上这个包会遇到六个名词。它们按**渐进披露**排列 —— 最小路径只需前两个。

| 名词 | 一句话 | 何时遇到 |
|---|---|---|
| `Runtime` | 引擎：模型、数据库、工具执行、策略装配 | 一上来 |
| `Query` | 用户这次想说什么、想怎么推进 | 一上来 |
| `Session` | 一场对话（产品里的 conversation / chat） | 要多轮时 |
| `Run` | 一轮执行的把手：迭代 / 订阅 / 游标 / 打断 | 要打断或重连时 |
| `Agent` | 这个助手是谁：人设、记忆、模型 | 要多人设时 |
| `Event` | 输出的词汇表 | 处理输出时 |

最小路径：

```python
runtime = Runtime(llm=my_llm, tools=[get_weather])
async for event in runtime.ask("今天天气怎样"):
    print(event)
```

完整路径：

```python
session = runtime.load_session(conv_id, owner_id=uid, keys=req_keys)
run = runtime.run(session, Query.text("帮我看下这个文件"))
return StreamingResponse(sse(run))
```

### 2.1 Runtime

进程级，构造一次。持有：LLM 客户端、数据库、工具集、以及各策略实现
（`runner` / `coalescer`）。

**判据：注入 Runtime 的一切必须是无状态的** —— 不记住任何单次请求。
违反这条，Runtime 就会退化成「每请求 new 一个」，门面也就不成其为门面。

> 命名：不叫 `AgentRuntime`，因为 `Agent` 是另一个名词；
> 不叫 `Engine`（SQLAlchemy 里 `Engine` 指连接池，会误导）；
> 不叫 `Client`（会误导成「连某个远程服务」）。

### 2.2 Session

**数据 + 对自身历史的操作，但不是执行者**：不持有 runtime 反向引用、不会自己跑
（跑一轮是 `runtime.run(session, query)`）。可独立构造、序列化、单测。

**历史操作一律按消息 id 寻址，不按位置。** 位置寻址是错误之源：客户端算出的序号
与服务端口径随时可能不一致（元消息计不计、前端 state 过期），一旦错位就静默删掉
不该删的消息。按 id 则要么精确命中、要么明确报「找不到」，没有中间地带。
（产品层 API 若仍按序号传参，翻译在产品层做 —— 协议不动，架构不将就。）

**截断防误伤是框架安全属性，默认开**（`guard_user_message_loss`）。
截断不可逆，判据是「会不会丢掉用户自己写的消息」——
丢助手回答正是重新生成的本意，不拦；丢用户产出则必须显式 `consent=True`，
否则抛 `TruncationNeedsConsent`（异常带齐了问用户所需的信息）。
只有调用方已在更上层做过等价确认时（导入、迁移脚本）才该关掉这个开关。

生命周期与部署形态匹配：**每次请求从 database 恢复，跑完即释放**，
下次用 `session_id` 再恢复。内存里不长期挂 session —— 状态的唯一真相在 database。

> 参照：Claude Code 的 `QueryEngine` 是**每对话**一个常驻实例，对话态由入口层
> `loadInitialMessages` 灌进构造函数。那适合「一个进程服务一场对话」的 CLI；
> 我们是多 worker + 热加载 + 跨进程续跑，常驻实例反而是负担。

### 2.3 Query

**定义严格取「贡献」之义：只有真正往对话里添了新东西，才需要 Query。**

按这个定义，一批看似相关的东西其实不是 Query：

| 看似是 | 实则 |
|---|---|
| 重新生成 | 没有贡献任何内容 —— 是 `session.truncate_after(id)` + 无输入地跑 |
| 续写 | 同样无输入 —— 就是 `runtime.run(session)` |
| 只订阅 / 进程重启接管 | 不推进对话，是 Run 层操作 |

于是 Query 只剩「谁贡献了什么」，由 `Contributor` 区分：
`USER`（用户说话）/ `ANSWER`（回应挂起的提问）/ `SYSTEM_EVENT`（后台事件触发的自主推进）。

**「续写」与「重新生成」不需要调用方声明** —— 从会话状态即可判定：

    跑之前最后一条是 user 消息     → 追加一条新的 assistant（即「重新生成」）
    跑之前最后一条是半截 assistant → 接着它写（即「续写」）

二者本就是同一条落位规则的两种情形。让状态说话而非让标志说话，可杜绝
「标志与状态不一致」这类 bug（真踩过：续写内容被拼了两遍）。

框架只解释 `content` 与 `by`；`attachments` / `refs` / `metadata` 原样带给产品层。

### 2.4 Run

**一轮执行的把手。它不是「一个待消费的流」，是「一个正在进行的过程」。**

```python
run.id                            # 身份
async for d in run: d.event       # 订阅：补历史 + 追新
run.subscribe(from_cursor=N)      # 从指定游标起（断线重连）
await run.stop()                  # 打断（只置标志，执行方正常收尾）
run.done / run.status             # 终态
```

**投递带游标**：订阅产出的是 `Delivery(event, cursor, replayed)` 而不是裸事件。
游标是重连凭据，放进每次投递的返回值里，让人想忘也忘不掉 —— 见下方警告。
`stop()` 只置标志不强杀：强杀会留下半截状态，执行方应在检查点看到标志后正常收尾。

内部结构是本设计里最微妙的一处：

**`Run` = 一份可寻址的合并日志 + 一根实时原始水龙头，两者用游标缝合。**

| | 内容 | 给谁 | 为什么 |
|---|---|---|---|
| live tap | 原始逐 token 帧 | 当前在线的订阅者 | 打字机效果要细 |
| coalesced log | 合并后的段（正文成段、工具增量合并） | 重连 / 新接入者补历史 | 重放五千个单 token 帧，网络与前端渲染都是浪费 |

合并发生在**写入时**，不是读取时：每个原始帧同时走两条路 —— 进合并器（攒成段落进日志），
和原样发给在线订阅者。合并器是**有状态的**，它维护一个「正在攒」的 pending，
只在攒不下去时（帧类型切换、index 变化、遇到不可合并项）吐出成段。
因此运行结束时必须 `flush()`，否则日志缺尾巴。

> **硬约束：游标必须由服务端注入，客户端不能自己数。**
> 日志的下标空间由合并器决定，与原始帧数不是一一对应 —— 客户端收的是原始帧、
> 日志存的是合并段，它无法通过「我收到几帧」推算自己在日志里的位置。
> 断线重连必须回传服务端发出的游标值。这一条不写进契约，第三方一定会踩。

### 2.5 Agent

**这个助手是谁**：人设指令、记忆、模型偏好。工具不归它：工具是部署能做什么（注册表），开了什么是会话状态。

它是**纯提供者**：对外只有两个文本方法 `persona(session, query)`（默认返回静态
`instructions`）与 `recall(session, query)`（经 Memory seam，失败降级为空串），外加
model 一项数据。怎么把这些放进 LLM 请求是 Runner 的事：`Runner.build_request`
从 Agent 读、`Runner.build_system_prompt(agent_soul, agent_memory)` 组织 system 的内容（覆写点，默认
人设在前记忆在后）。Agent 不知道请求长什么样 —— 请求是 wire 层的形状，身份不是。

之所以是独立名词而非 `Runtime` 的配置：**一个进程里可以有多个人设**，
它们共享同一个 LLM 客户端与数据库。若把人设塞进 Runtime，两个 agent 就得两个 Runtime，
而它们的基础设施部分完全相同 —— 那是错误的切分。

心智上：
- `Runtime` = 基础设施，运维关心
- `Agent` = 这个助手是谁，产品关心
- `Session` = 某个 Agent 的一场对话

**记忆属于 Agent**，因为记忆的三个性质都指向 agent 身份而非某场对话：
长期属于这个助手、在拼 prompt 时被读、回合结束后被更新。

框架与产品的界：**「agent 有记忆、记忆参与 prompt 构建、回合后更新记忆」是机制，进框架；
「记忆存哪个 key、用什么 prompt 蒸馏、多少天过期」是策略，产品实现。**

### 2.6 Event

输出词汇表。分两类：

- **框架事件**：文本/思考增量、工具调用装配、工具执行与结果、步与运行终止、挂起/取消/错误
- **`ProductEvent`**：产品层自定义帧的直通通道，框架不解释其内容

SSE 序列化：注入槽 `runtime.wire`，默认**官方标准版** `WireCodec`（§3 表）；`runtime.sse_stream(run)` 一行接流。

### 2.7 人在回路：工具要问人

有些工具跑到一半需要一个人来定夺（选择题、危险操作确认、授权）。框架的表达只有一个对象：
工具 handler 返回 `InteractionRequest(kind, payload)` 而不是结果。框架据此：

1. 记挂起标记（`Runner.interaction_marker`，写进 `Session.suspended_field` 并手术落盘），
   裁掉同批未执行的 tool_calls（`Session.truncate_tool_calls_after`，改动的那条单独重写）；
2. 发 `InteractionRequested`（要问什么）与 `Suspended`（本轮停在这）；本轮终态 `SUSPENDED`，
   run 收尾、不占槽。

回应是一次新的 run：`Query(by=Contributor.ANSWER, content=…)`。它不落成 user 消息 —— 首步
`Runner.apply_answer` 经 `resolve_interaction(pending, query)` 把回应翻成挂起那次调用的**工具
结果**，追加 tool 消息（挂起调用若已不在历史里则补一条合成 assistant 调用）、清标记、落库、发
`InteractionResolved`，然后模型看着结果接着跑；翻不出结果（回应缺失）则收束，不调模型。

产品层的三个覆写点：`interaction_marker`（标记多记什么）、`on_interaction_requested`（推送、旁路
登记）、`resolve_interaction`（按 `kind` 把回应变成结果 —— 确认通过时可能要真的把那次调用执行掉）。
框架自带 `tools/ask_user.register_ask_user_question`（kind=`ask_user_question`）作为第一种；
产品层可传自己的工具文案。

---

## 3. 扩展点

| 协议 | 职责 | 默认实现 |
|---|---|---|
| `Runner` | 驱动一轮执行。产品继承它覆写步骤 | **能用**（不只是能跑，见下） |
| `Database` | 会话持久化。冷热分层、加密、键布局皆为其内部事 | `InMemoryDatabase` |
| `Coalescer` | 实时事件 → 日志段 | `PassthroughCoalescer`（恒等，游标即事件序号） |
| `Inbox` | 回合外输入的投递队列：存哪、跨进程怎么可见是部署事实；**何时轮询、怎么落历史、怎么续跑是框架机制**（`run_step` 间隔点轮询 `pending_step_input` / `should_continue` 收束点轮询 `pending_input`） | `MemoryInbox`（进程内；`runtime.deliver(session_id, msg, when=…)` 开箱即用） |
| `WireCodec`（`runtime.wire`） | 事件 → wire 字节。**默认即官方标准版**（与其它默认"最简可跑参考"定位不同——直接用于生产）；注入槽是"改一类帧 / 换整套协议"的正名位置。框架调用点：`runtime.sse_stream(run)` 标准端点体 | `WireCodec`（`WIRE_TYPES` 词汇表前后端共用；字符串直通与产品层自有 wire 共存） |

### 3.0 形态：钩子仍在，但基类里就有能用的实现

扩展点保持**钩子形态**（一组具名的覆写点），但与旧设计有本质区别：

> **基类的钩子不是空的 no-op，而是已经把该做的做了。**

产品继承即得落库、历史通知、新输入续跑等行为，**不必在子类里重写一遍**；
只在要改默认时才覆写。空钩子等于把活推给产品 —— 那正是我们要摆脱的。

配套的防误伤：默认行为拆成更小的具名方法（`persist` / `notify_history_changed`），
产品想换通知方式就只覆写通知那个，落库不会因为忘了 `super()` 而丢掉。

### 3.1 Runner：为什么是继承而不是钩子

**这是本设计中改动最大的一处，需要说明它替换掉了什么。**

当前实现有 33 个钩子方法（`_FlopsAgentHooks` 20 个 + `_FlopsRunHooks` 13 个）
和 **97 个 scratch 键**。它们的来历是：

- 钩子的发明动机是「怎么把一个 2500 行的巨型函数切开而行为不变」——
  它是**迁移用的接缝**，13 个钩子一一对应内联循环里的 13 个切口。
- `scratch: Dict[str, Any]` 的来历更直白：钩子被切成一堆**无状态函数**后，
  它们需要共享原本在同一个闭包里的变量。scratch 字面就是
  **「那个巨型函数的局部变量，导出版」**。

两者都是「我们怎么走到这儿」的痕迹，不是「开发者需要什么」的答案。
从零设计的 runtime 不会长出 33 个生命周期钩子加一个无类型字典。

**替代方案：`Runner` 是一个每轮实例化的类，产品继承它覆写步骤。**

```python
class FlopsRunner(Runner):
    async def build_prompt(self): ...
    async def before_tool(self, call) -> ToolGate: ...

runtime.runner = FlopsRunner        # 赋「类」，不是实例
```

> **关键：`runtime.runner` 存的是类（或工厂），不是实例。**
> 存实例 = 每进程一个 = 无法持有本轮状态 = scratch 原地复活。
> 存类 = 每轮 new 一个 = `self` 就是状态容器 = 97 个字符串键变成有类型的实例属性。
>
> 附带说明：若 `run()` 写成一个大 async generator，其**局部变量**也是天然的每轮状态；
> 但一旦要把步骤拆成可覆写的方法，子方法就看不见那些局部变量 ——
> 我们今天的 `generate_response` + 33 个钩子正是这么长出 scratch 的。
> **「可覆写」与「单例 runner」天然打架。**

代价与取舍：继承是单链，两个互不相关的扩展（如安全审核 + 遥测）需要 mixin 硬拼；
钩子是组合，可以叠层。我们接受这个代价 —— 产品实现只有一个，
为一个假想的多扩展需求去忍受 33 个钩子 + 97 个 scratch 键，不划算。

> 参照：Claude Code 的 `QueryEngine` **实际上从未被继承**（`extends QueryEngine` 零命中），
> 它的定制走 config 对象里的回调（`canUseTool` / `getAppState` / `snipReplay`）。
> 我们选继承是因为量级不同：它的定制点是个位数回调，我们是 33 个覆写点 + 97 项运行期状态。
> 用配置回调表达这个量级，就会退化回「一堆无状态函数 + 一个共享字典」。

### 3.2 Coalescer：机制进框架，策略进产品

- **机制进框架**：日志 + 实时 tap + 游标缝合 + 多订阅者。这套东西任何
  「可重连的流式 agent」都需要，且难写对（锁、竞态、订阅者进出、flush 收尾）。
- **策略进产品**：哪些帧能合、怎么合，是与前端渲染逻辑对死的契约。

协议只有两个方法：`feed(frame) -> List[part]` 与 `flush() -> List[part]`。
默认实现是恒等，第三方得到「重放 == 实时」的最简单行为。

> 当前 `flops_agent/run/coalescer.py`（351 行）**满是产品知识** ——
> 它认识 `tool_result_chunk` / `attachment_transfer` / `tool_call_delta` 这些我们自己的帧类型，
> 甚至含有「attachment_transfer 不能合并，否则界面长时间无进度」这类产品判断。
> 按本设计它应搬回产品层，框架只留 seam。（**欠账**）

### 3.3 Database：协议粒度决定冷热分层能否实现

冷热分层是**产品的靴子** —— 性能/成本权衡由产品的规模、预算、延迟要求驱动。
第三方跑个小 agent，要的是单 SQLite 文件甚至内存，不该被迫接受 Redis+SQLite 双写。

**但框架的协议粒度决定了产品能不能穿这只靴子。** 旧协议（`ConversationStore`）
粒度是错的，证据：

```python
def save(self, user_id, conversation_id, conversation, *, unchanged_prefix_len=None)
```

`unchanged_prefix_len` 的注释写着「让实现走前缀截断快路径（跳过不变前缀的
re-encrypt/ratchet/upsert）」—— 这是**产品的加密性能优化，漏进了号称中立的框架协议**。
它之所以必须存在，是因为协议太粗：只有一个胖 `load()` 返回整个会话、
一个胖 `save()` 写回整个会话，产品想只改尾巴，只能反过来教框架「我这次只动了后面」。

同理，`load()` 返回整个合并态会话，意味着冷数据没法惰性加载 —— 一上来就全热了。

应拆成粒度足够细的操作，让分层成为纯粹的实现细节：

```
load_meta(session_id)                    会话元数据
load_messages(session_id, range)         按范围取消息（冷数据可惰性 / 分页）
append_messages(session_id, msgs)        追加（最常见的写，天然快）
truncate_messages(session_id, keep_n)    截断（regenerate 用）
patch_meta(session_id, fields)           元数据局部更新
```

**检验标准（已通过）：`unchanged_prefix_len` 能否从协议里消失** ——
因为「追加」与「截断」本就是两个独立操作，不需要产品告诉框架「我只动了后面」。
`Database` 落地后该参数已不复存在，粒度检验通过。

---

## 4. 加密与密钥

零知识加密：服务端不持钥，密钥随每次请求由客户端带上来。这带来两个设计约束。

**密钥的作用域应等于「这次运行」，不是「这场对话」。**
`Session` 会进池子并在回合结束后仍可能被找到（为了打断 / 接流），
一个池中对象长期持有明文密钥会扩大泄漏面。密钥应随 `run` 走，跑完即释。

**解密时机**：生产现走「装载即全量解密」（最简单）。它发生在用户等待的最前端，
每一毫秒都直接加在首 token 延迟上。实测参考：2500 条消息的加密会话，
全量重写 ~3.3s，其中**解密只占 270ms** —— 瓶颈在重新加密与落库，不在解密。
候选方案：

- *异步预解密*：load 立刻返回，后台线程解密，run 到需要时等待。实现简单；
  但若本轮只用到最后 20 条，前面的解密就是浪费（虽然浪费在后台）。
- *惰性解密*：以密文形态返回，谁读谁解。省得彻底，但**所有消费者都得知道
  「这可能是密文」** —— 我们在这类问题上栽过：加密字段化时，
  GC 因为把密文字段判成空而吃过数据。
- *按投影解密*（倾向）：只解 LLM 投影真正要用的那段尾巴，更早的历史按需再解。
  既省又不必让消费者处理密文。**现状是全量解密，此项为待优化的开放设计。**

工程约束：解密走 `cryptography` 的 C 扩展，可用 `asyncio.to_thread` 真并行；
但**不能把数据库读也塞进线程** —— 我们有过同步 Redis 调用钉死事件循环导致全站卡死的事故。
读仍在主循环异步做，只把纯 CPU 的解密丢线程。

---

## 5. 边界：框架拥有 vs 产品层注入

**总原则**：服务型框架的本体就是运行监护——后台执行、优雅关停、打断、重启续跑、
跨进程接流。**编排机制进框架，部署事实走协议注入**（与 Database 协议同构）。

### 框架拥有

- **执行与投递分离**：`Runtime.start()` 起后台任务驱动 Runner；`run.subscribe(
  from_cursor)` 只读订阅，订阅者来去自如。产品的断线重连游标就是框架游标的字段名
  直译；合并单点在 `Coalescer`（绝不能在它之外再合一次——游标会错位）。
- **持久化**：`RunStore` 协议——Run 构造即 create_run、emit 落段、finish 落标；
  latest 索引承载「run_id 为空的回放定位」。运行中的 run 问框架池，回放问 store +
  `from_redis` 只读重建（进程内 registry 无需产品自建）。
- **打断**：入口唯一 `run.stop()`（幂等）。跨进程/跨重启意愿在 store
  （`request_stop`/`stop_requested`）；`Runtime.start` 自动起 stop watcher 把 store
  意愿搬成内存标志，检查点逐 chunk 读内存标志（零 IO）。`Run.on_stop` 监听器把打断
  当场传播给**在途**外部执行（检查点只能停在边界，正在跑的长工具要有人当场喊停）。
- **关停与恢复**：`Runtime.shutdown()`（interrupt 打断不终结、唤醒所有订阅者）；
  `Runtime.recover(resume, on_gave_up)`（枚举待恢复 run / 孤儿清理 / mark_resuming
  断路器熔断毒丸 run / 后台调度产品层 resume 钩子）；**步内续派**：派发前落库 + 登记
  （`Runner.before_dispatch` / `record_dispatches` → `RunStore.record_dispatch`），续起首步
  `Runner.resume_dispatch_plan` 接着派不问模型、登记经 `ToolContext.resume_of` 交执行器。
- **远端执行端的投递**（`flops_agent.executor`）：server ↔ 执行端的消息词汇
  （`protocol`：auth / run_tool / cancel_tool / stream_chunk / stream_meta / result / failed /
  tool_result_ack）与 server 侧投递中枢 `ExecutorLink`（派发、等结果、终态按 task_id 去重、
  无人等待时暂存、ack；`resume=True` 只等不重发）。执行端在 ack 前保留终态并重连重发
  （outbox 语义）是协议的一半，写在 protocol 模块文档与 sample_product 里。
- **失败与取消的收尾**：`Runner.describe_error(exc) -> str` 把失败翻成给用户看的文案
  （`Error` 事件 message，默认异常原文）；`drive` 在任务被取消时仍 `finalize` + `finish`（订阅者
  收到哨兵、终态落 store）再原样上抛，且不清会话标记（关停中断的 run 由 recovery 续跑）；显式
  `stop()` 后的硬取消经 `on_cancelled` + `Cancelled` 事件收尾。`on_run_end(status)` 在 `finish`
  之后调（取消路径也调，在上抛之前），只做本轮资源释放 —— 与 `finalize`（finish 之前，还能落库发帧）分工。
- **工具包**：`ToolRegistry`（`Runtime.registry`）按路径分包登记工具与包元信息；一场会话开了哪些包是
  `Session` 的正式字段（`opened_packages`，写权在框架：`Runtime.open_packages / close_packages`，
  落盘走 `patch_meta`；截断历史后 `Session.opened_packages_from_history` 重放）；开关包两个导航工具
  框架自带（`register_navigation_tools`），产品层只传文案。本步模型看到什么 = `Runner.visible_tools()`：
  根 + 有效已开包（含叠加包）的工具，按包 / 工具的 `requires` 与 `hidden_when` 标签对
  `Runner.available_capabilities()` 过滤（标签语义产品层自定）。`Runtime(tools=[fn])` 是登记进根包的
  语法糖，默认执行器 `DefaultToolExecutor` 按注册表分发（同步 / 异步函数都行）。工具不归 `Agent`。
  **分流归框架**：工具登记时标 `route`（`ROUTE_EXECUTOR` = 送远程执行端），dispatch 按标注经产品层注入的
  `ToolRouter.dispatch_to_executor` 投递，没有 router 就明确报错；产品层不再维护「哪些名字归执行端」的名单。
  框架自带 `/tools/on_executor` 分组包与 `/tools/on_executor/basic` 九个基础工具（`register_on_executor_package`：
  跑命令 / 列目录 / 检索 / 读写改文件 / 后台任务列停等），名字与 schema 是 server 与执行端两个仓库的契约；
  产品层往同一路径追加工具或挂兄弟子包，包文案产品层先登记则沿用。
- **读时投影**：`Runner.project_messages()` —— **存下来的历史与发出去的消息不是一回事**。
  每次组装请求都现算（纯函数，可随便重算），默认恒等；产品覆写它接压缩摘要、工具结果分级裁剪、
  图片保留策略、各家 provider 的 wire 改写。为什么不增量维护一份平行 wire 列表：那样每个往历史
  追加的地方都得记得同步追加，漏一处就静默错位（真实事故：续起把工具结果注入历史后没同步投影，
  wire 里那个调用悬空，模型误判「已取消」）。实测两千条消息的会话投影一次几十毫秒，相对一次 LLM
  往返可忽略。
- **压缩机制**（`flops_agent.engine.compaction`）：`project_messages()` 该用什么算法的框架默认
  答案，把「机械裁剪」（`ProjectionConfig`：CJK 感知 token 估算、工具结果新旧分级软裁、user 文本 /
  tool_call 参数软裁、图片只留最近几张）与「真的对历史做总结」（`CompactionPolicy` 的触发/切分点
  规划 + 质量门 + `default_summarize` 默认总结 agent）分开实现——前者纯函数无副作用、每次现算；
  后者调 LLM、产生持久化的 `CompactionRecord`（`flops_agent.seams.compaction_store.
  CompactionStore` 协议，未来给的读时投影与压缩记录存储契约），不是每次请求都做。两者共享同一套
  字符/token 计量原语，因为压缩判定"现在多大"与投影"尾部裁成什么样"必须同口径，否则会来回抖动。
  产品可以整个替换（换 tokenizer、换总结策略），但多数场景下框架默认值已经是生产验证过的实践——
  产品只需把自己的阈值数字（`config.py`）与模型窗口解析、LLM 路由构造进 `ProjectionConfig` /
  `CompactionPolicy`，不必重写算法。
- **活体流式累积器**：`Runner.stream_acc`（`StreamAccumulator | None`）——`stream_llm` 每次尝试一
  创建就赋给它，随 `consume_stream` 逐 chunk 现改。为什么需要单独暴露：`self.assistant_text` /
  `reasoning_text` / `tool_calls` 只在流**正常走完**后才从累积器提交（见 `stream_llm` 末尾），
  `consume_stream` 返回 `False`（打断）或抛 `CancelledError` 时都不会走到那一步，三个字段仍停在
  步顶的重置值。取消 / 中途打断的收尾如果要知道"目前已经攒出了多少"，就得读 `self.stream_acc`，
  不然只能自己在 `on_chunk` 里另起一份平行累积——产品层真的这么干过，两份独立维护的正文/思考/
  tool_call 分片，一份来自框架的 `StreamAccumulator`、一份自己手搓，迟早漂移（`absorb_reply_rescue`
  当时就得手动同步一遍）。退役平行累积器、统一读 `stream_acc` 后，产品层的静默救回、打断快照
  两条覆写都干净了不少。`Agent`（人设 + 记忆）作为纯提供者，`Agent.persona` /
  `Agent.recall` 给文本，`Runner.build_system_prompt` 组织进 system；记忆经
  `Agent.schedule_remember` 在回合结束后台更新、失败不影响本轮。
- **会话操作**：`Session` 按消息 id 或用户回合序号寻址（`truncate_after` /
  `rewind_to_user_turn`），越界明确报错、丢用户产出须 `consent`；第一条用户发言
  自动命名标题（`derive_title` 可覆写）。
- **回合外输入投递**：`Inbox` 协议 + 两个边界（收束点 / 循环间隔点）的轮询与
  续跑归框架（`pending_input` / `pending_step_input`）；队列存储、消息加密、
  多端可见性是部署事实，产品层实现协议注入（Flops：Redis 待发队列 = turn 级、
  穿插队列 = step 级，SSE 帧序由产品钩子保持）。
- **会话活跃 run 标记**：`Session.active_run_field`（+started 伴生键，产品层可改名
  对齐遗留 wire）由框架当**单一 owner** 维护 —— `Runtime.start` 写入、`Runner`
  终态守卫清除（现值是自己→清；指向别的活 run→不动；死指针→一并清），落盘走
  `Database.patch_meta` 手术写（值 None=删字段）。动机是查询速度：产品层 hydrate /
  侧栏快照读会话即知「在跑吗」，零额外查询；进程内权威判定仍是 `runtime.runs`。
  多写者维护此字段出过真事故（陈旧快照全量落库擦掉活指针），产品层应把它当只读。

### 产品层注入（部署事实）

- OS/进程层：uvicorn / reload / 信号接线；
- 密钥监护：keystash flush/take（零知识密钥不进通用框架）、每请求 K_conv/K_agent
  解包与 contextvar 透传；
- 存储客户端供给：`Database` / `RunStore` / `ConversationStore` / `DispatchLedger` 的
  Redis/SQLite 实现（取消意愿按会话存、派发登记与终态暂存的 TTL 口径都是实现里的部署事实）；
- 执行端传输与目录：WebSocket 端点与鉴权、设备归属、在线表、路由决策（发给哪台）；
  `ExecutorLink` 只认一个 `send` 回调与交来的每条回传。
- LLM 客户端：`LLMStreamClient` 实现（供应商坑修补 + 退避重试在此）；
- 在途工具喊停的传输：对执行端下发 `cancel_tool`（`Run.on_stop` 触发的注入点）；
- 恢复重起跑：endpoint 自调用（含 keystash 取钥）与熔断清指针，作为
  `Runtime.recover` 的两个钩子。

### 已知的设计-实施偏差（有意保留，非欠账）

- `/cancel` 端点仍**直接**下发 executor cancel_tool（覆盖无活跃 run 的后台任务
  场景；与 on_stop 监听的双发幂等）。

### 演进纪律

改这套代码时的两条判据，比「函数太长要不要拆」更有用：

1. **问「这段逻辑属于哪个名词」**，不问「要不要拆短」——这样每次动手都有归属依据，
   做完能判断离目标近了没有。
2. **每一步双点 golden 对拍**（`server_golden_harness.py` 的
   `_sse_serialize` 采样 + 订阅出口字节）。帧序一旦对不上，逐条改才知道是哪条错了。

## 6. 待办

框架演进的全部待办（新增能力 / 产品→框架对齐 / 文档欠账 / 非缺口澄清）收在唯一
一份 [`TODO.md`](TODO.md)。此处不复列，以免两处失同步。

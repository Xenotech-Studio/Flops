# 一次聊天请求的代码走读

> 按执行顺序走一遍：用户发一条消息，到 system prompt 拼好发给模型，再到上下文环的数字被读回来。
> 代码引用的写法：链接文字是反引号包住的一段**唯一片段**，链接目标是文件路径；片段须在目标文件里恰好出现一次，
> `scripts/check_doc_refs.py` 在 pre-commit / CI 里校验，文档过期会被当场逮住。不用行号——行号会漂。
> 每站只说"在哪、做什么、为什么这样"。第四站是主循环的骨架，之后五站是循环里的关键环节。

## 全景

```
POST /api/conversations/{id}/chat_v2            server.chat_stream
  装载会话（钥匙进 contextvar）
  贡献落位（请求 → Query）
  runtime.start(session, query, keys, context)  ← 起 run：同进程后台协程
  return SSE(_chat_v2_subscribe_stream(run))   ← 端点到此结束，run 在后台继续

Runner.drive → loop
  _assemble_run_context   run 开始一次：解析绑定 agent；预建 system 量尺寸给压缩规划
  每步：plan_step → _prepare_step
          _step_tool_facts            本步事实（已开包 / 技能 overlay / 在线执行端）
          复用预建的 system 或 _build_system_prompt_content 重建
              取材料 → 去重参照 → FlopsAgent.persona → FlopsMemory.recall → build_system_prompt → 量尺寸
        build_request → _build_completion_kw   dashscope 缓存整形 → （逐对话开关）落盘 → 发模型
  run 末尾：投影数字快照写进会话 meta（context_projection_snapshot）

GET /api/conversations/{id}                    读快照回上下文环，不重算
```

## 第一站：进程启动时的装配

[`runtime.agent = _FlopsAgent(memory=_FlopsMemory(runtime.llm))`](../../server.py#L12416)

```python
runtime.agent = FlopsAgent(memory=FlopsMemory(runtime.llm))
```

整条链唯一的"身份"对象，进程级一个。它不持有任何内容：人设和记忆每步按会话绑定的 agent 动态读。
[`class FlopsAgent(Agent):`](../../backend/agent/conversation_system/flops_memory.py#L142) 与 [`class FlopsMemory:`](../../backend/agent/conversation_system/flops_memory.py#L50)。

## 第二站：HTTP 入口

[`@app.post("/api/conversations/{conversation_id}/chat_v2")`](../../server.py#L20114) → `chat_stream`。
用户常规发消息走这个入口；重启后续跑、后台任务触发、挂起后续起也直接调它并传 `http_request=None`。
普通对话绑定加密 Agent 时，未采纳的推荐选项经 `GET /api/conversations/{conversation_id}/protected-replies/snapshot` 在 Core 解密，用户采纳（点击或 Tab 选中/编辑）后作为普通用户文本复用本 `chat_v2` 入口发送（旧端点 `POST /api/conversations/{conversation_id}/protected-replies` 仅作历史与旧客户端兼容保留）。

四步：

1. **装载**：`unwrap_request_keys` 把请求带来的 K_conv / K_agent 放进 contextvar（零知识：服务器不持钥匙，
   只在这次请求的上下文里有）；`runtime.load_session` 经 FlopsDatabase 装会话。
   **明文对话走的是同一条路**：加密与否只在 `unwrap_request_keys` 里判断一次，未加密的位返回 `None`，
   后面 `runtime.start(keys={"k_conv": …, "k_agent": …})` 原样透传，Database 看到 `None` 就按明文读写；
   两位独立（对话加密而绑定 agent 未加密时只有 k_conv 有值）。端点不为加密分叉。
2. **贡献落位**：把请求翻成一个 `Query`（新消息 / 重答 / 继续 / 续跑）。这是产品协议，框架不管。
3. **起 run**：[`context=_req,`](../../server.py#L20745) `runtime.start(session, _query, run_id=…, keys=…, context=_req)`。
4. **订阅流**：返回 SSE，内容是 `_chat_v2_subscribe_stream(run)`。端点到此结束。

## 第三站：起 run 和订阅

**起 run**。`Runtime.start` 末尾，[`async def _drive() -> None:`](../../backend/flops_agent/src/flops_agent/engine/runtime.py#L1101)

```python
async def _drive() -> None:
    try:
        await runner.drive()
    finally:
        self.runs.discard(run)

run.task = asyncio.create_task(_drive())
```

- `runner.drive()` 是一轮执行本身（循环、调模型、跑工具、落库）。
- `try/finally` 只为一件事：不管正常结束、异常还是取消，都把 run 从进程内的池 `self.runs` 摘掉（和前面的 `add` 配对）。
- `create_task`：**同进程、同事件循环里的一个后台协程**，不是线程也不是进程。`start` 不等它，立刻返回 `run` 把手。
- `start()` 内部没有 await：Run 构造、落盘、池注册在同一同步段完成，后台任务到下一个 await 点才开跑。

**订阅**。端点拿到 `run` 把手后返回 SSE，内容是 [`async def _chat_v2_subscribe_stream(`](../../server.py#L12309)：对 `run.subscribe(from_cursor)` 的薄包装，三条约定：

- 回放段（来自合并后的日志）原样吐，不注入游标；
- 实时段注入 `_replay_from` 游标，断线重连从游标续；
- SIGTERM 时抢在 ASGI cancel 之前吐 `reload_pending`，让客户端知道要重连。

"执行与订阅分离"就落在这两段之间：执行已在后台推进，订阅者来去不影响它；断线重连只是再订阅一次、从游标续。

## 第四站：主循环 `drive`

后台协程里跑的是 [`async def drive(self) -> RunStatus:`](../../backend/flops_agent/src/flops_agent/engine/runner.py#L196)。一轮执行的
整个生命周期都在这一个函数里，分三段：开场、步循环、收场。三段的**顺序、终态和守卫由框架定**，每一段里**具体
做什么由产品经钩子提供**。下面把两者合在一张图里看：

```
drive
  accept_query      贡献落位。产品：no-op —— 贡献在端点侧已经落位并持久化
  on_loop_start     开场。产品：请求事实、TTS 合成器、prelude 帧、_assemble_run_context（第五站）、
                    模型 / 用量 / 代理上下文、模型与 Key 门槛（不过则抛 PreflightError）、标题帧、投影帧、执行端取消回调
  loop              步循环（框架）
    while True:
      stop_requested   → on_cancelled → Cancelled 帧 → STOPPED
      run_step         一步（见下）
      suspend_marker   → SUSPENDED，等另一次请求续起
      should_continue  否 → on_loop_end → LoopFinished → DONE
      step += 1
  finalize          收场，在 finish 之前。产品：会话日志、上下文撤销、TTS 收尾、完成 / 失败推送、记忆更新（只在 DONE）
  run.finish        终态落 store，订阅者收到结束
  撤活跃标记 / 处理挂起标记（框架，带守卫）
  on_run_end        在 finish 之后，只做释放。产品：密钥登记、keystash
```

**一步之内**（框架 `run_step`，产品不覆写步体，只覆写其中的钩子）：`plan_step`（含第六站 `_prepare_step`）→ `stream_llm`
（第九站发请求、消费流）→ `build_reply` 落 assistant 轮 → 有工具调用则 `prepare_dispatch` + 逐个 `handle_tool_call`
（挂起在这里返回）→ 吸收本步到达的插队输入 → 返回是否继续。

**挂起与续起**（框架交互协议）：工具 handler 返回 `InteractionRequest`（如框架自带的
`ask_user_question`）→ `Runner.suspend_for` 记挂起标记、裁掉同批未执行的调用并单条重写落库、发
`InteractionRequested`（产品 wire 映射成 `ask_user_question_required` 帧）与 `Suspended`（`suspended_awaiting_user`
帧，客户端与 done 同样收尾）。用户回应经 `/ask/answer` 等决策端点写下决策后，服务端自起一个 run，body 带
`resume_user_interaction`（选择题另带 `answers`），第二站把它变成 `Query(by=Contributor.ANSWER)`；首步
`FlopsRunner.plan_step` 调框架 `apply_answer`，它经产品 `resolve_interaction` →
`interrupt_helpers.resolve_pending_interaction` 按 kind（选择题 / 敏感确认 / 批量标题授权 / 对话访问授权）读决策
记录翻成工具结果注入历史、清标记、发 `InteractionResolved`（`tool_result` 帧带 `resumed` + `tool_call_id`），
后续 `build_request` 从历史现算投影再让模型接着跑；决策未定则收束、不调模型。

**两条非常路径**：

- 异常：`describe_error` 把异常翻成用户可读文案（产品用 `error_reporting` 归类；门槛失败的原文即文案）→ 经
  `Runner.emit` 发 Error 帧 → finalize → finish(FAILED) → on_run_end。
- 用户中断：框架只创建一次取消收尾任务。产品层按框架的流和派发状态追加快照，待提交的工具终态仍走原授权门槛。
  快照保存后才发布 Cancelled 帧并结束运行。保存失败走 Error + FAILED，取消接口返回 503。
- 热重载取消保留会话标记供恢复接管。模型请求里的重复工具 ID 只在发送副本上重映射。旧历史缺少可靠归属时，保留调用、
  原始结果正文和轮次，并给缺失响应补占位。

后面五站按顺序展开开场、每步准备、system 建造与组织、发请求，以及 GET 怎么把结果读回来。

## 第五站：run 开始的一次性装配

[`async def _assemble_run_context(`](../../backend/agent/conversation_system/flops_runner.py#L1086)，`loop` 里只跑一次：

1. 解析这场对话绑定的是哪个 agent（`self.bound_agent`）。
2. [`_sys_text = await self._build_system_prompt_content(`](../../backend/agent/conversation_system/flops_runner.py#L1124)：按本步事实**预建一份 system**，量出字符数 / token 数
   （`primary_cc` / `primary_tok`）交给紧随其后的压缩规划；文本连同当时的事实存进 `_prebuilt_system_prompt` 给首步复用。
3. tools schema 估长、上下文压缩规划、入口 drain。

## 第六站：每一步的准备

[`async def _prepare_step(`](../../backend/agent/conversation_system/flops_runner.py#L1435)（框架 `run_step` 执行到 [`plan = await self.plan_step()`](../../backend/flops_agent/src/flops_agent/engine/runner.py#L339) 时进入产品的 `plan_step`，第一件事就是调它）：

1. `_step_tool_facts()`：本步事实 = 已开包、技能 overlay、有效工具域、在线执行端、在线资源节点。
2. 据此算 `available_tools`、`tool_domains_current`。
3. 复用判定（[`_pre = self._prebuilt_system_prompt`](../../backend/agent/conversation_system/flops_runner.py#L1471)）：预建那份的（已开包, 技能 overlay）与本步一致就直接用，
   否则 `_build_system_prompt_content` 重建。按事实比对而不是按步数，是防"run 开始到首步之间用户在别的设备开了包"。
4. 得到 `_sys_content` 后记进 `_step_system_content`；真正的 wire 消息到 `_build_completion_kw` 里现算。

## 第七站：建造 system（核心）

[`async def _build_system_prompt_content(`](../../backend/agent/conversation_system/flops_runner.py#L1493)，run 内 system 的**唯一**建造入口。按顺序读：

| 步 | 代码 | 说明 |
|---|---|---|
| 取材料 | `_pkg_catalog / _opened_prompts / _runtime`，挂到 `self` | 工具包目录、已开包提示、运行时字典（日期/设备/技能…） |
| 去重参照 | `self.build_system_prompt("", "").strip()` | 人设和记忆传空，得到的就是"平台各段"，给记忆去重用 |
| 读人设 | `FlopsAgent.persona(session, agent_id=…)` | 从 `agent:{uid}:{aid}` 读 SOUL 并格式化 + 身份衔接句 |
| 读记忆 | `FlopsMemory.recall(session, reference_text=去重参照)` | 同一命名空间读长期 + 近期记忆，去重；本 run 首次读出的最终文本（空串也算）定格在 worker 内存（`run_memory_snapshot`），之后各步逐字复用；授权前提或绑定变了、续起找不到原定格（热重载 / 换 worker），不用旧文本、不停 run，按当前身份与权限现读一次再定格 |
| 组织 | `self.build_system_prompt(人设, 记忆)` | 纯拼装 |
| 量尺寸 | `primary_cc = len(…)`、`primary_tok = estimate_tokens(…)` | 量的是真正发出去的这份 |

只有"读人设 / 读记忆"两步慢（Redis 读，实测每步合计约 3.5 ms）；`build_system_prompt` 本身约 0.1 ms，所以可以被调两次。
加密 agent 的解密就在这两步里发生，靠第二站放进 contextvar 的 K_agent；没有钥匙时读到密文、上层给降级文案。

## 第八站：system 怎么组织

产品版 [`def build_system_prompt(`](../../backend/agent/conversation_system/flops_runner.py#L1632)，
框架默认版 [`def build_system_prompt(`](../../backend/flops_agent/src/flops_agent/engine/runner.py#L1276) 的覆写。

- 框架默认版：人设、记忆两段，每段 strip、空段跳过、`"\n\n"` 相连。
- 产品版：八段平铺 —— 人设、记忆、平台身份与规则、工具包目录、执行端技能、运行时上下文、激活技能（旧版兼容）、回复风格 ——
  同样的连接约定。每段一行 `append` 加注释；六个平台段的 format 函数在 [prompts.py](../../backend/agent/llm_system/prompts.py)。
- **纯函数，不做 I/O**。往段里加东西别塞数据库查询。
- system 的每个字节都影响模型行为与 dashscope 缓存命中，golden 的 `tests/golden/server/*.system.txt` 逐字节锁着。

框架与产品的分工：框架定"Runner 从 Agent **读**文本（`persona()` / `recall()`）再组织成 system"，Agent 不知道请求长什么样；
产品只多加了六段平台内容。

## 第九站：发出去、落盘、快照

- 产品的 [`async def build_request(`](../../backend/agent/conversation_system/flops_runner.py#L3495) 不调框架的：system 要在
  dashscope 显式缓存整形**之前**就位，所以走自己的 `_build_completion_kw`。
- `_build_completion_kw` 每步调用 `project_messages()` 从 `session.messages` 现算历史投影，再把 `_step_system_content`
  套到首条 system 前；因此续起注入的 answered 工具结果不会被旧快照漏掉。
- 请求原文落盘（[`if capture_request and not protected_agent_run:`](../../backend/agent/conversation_system/flops_runner.py#L3678)）：全局 `FLOPS_DEBUG_LLM_LOGS` 开启时全记；否则仅会话 meta 的 `llm_request_log` 为 True 时写，显式传 `force=True`。关闭单会话须写 False，不能删除字段。
  （逐对话开关默认关闭。加密会话和受保护的 Agent run 会拦截明文请求归档）。
- run 快结束时（[`conversation["context_projection_snapshot"] = _proj_snap`](../../backend/agent/conversation_system/flops_runner.py#L4255)）：上下文投影的**数字**（含第七站量出的尺寸）写进
  会话 meta 的 `context_projection_snapshot`，带 `as_of`。无正文，只有数。

## 第十站：读回来

`GET /api/conversations/{id}`（[`_proj_snap = cast(Optional[Dict[str, Any]], conversation.get("context_projection_snapshot"))`](../../server.py#L18034)）：上下文环一律读快照，
刷新只依赖模型窗口的派生字段后返回，标 `source=snapshot`。明文、加密对话同一条路；GET 没有钥匙，本来也只能这样。
run 进行中客户端不用等 GET：每步的 `context_projection_l1` 帧直接从 SSE 拿。

## CoBrowser 网站任务的回执

前端和后端模式在云端登记后共用 SQLite 租约与 outbox。只有站点业务终态进入后台唤醒门禁。登记、租约终止和用户撤销仍写入回执，活跃 run 在收束时落下这些回执后可以直接结束。详见 [外部网站等待子系统](../../backend/subsystems/external_wait_system/README.md)。

## 三个容易误解的点

1. **Runner 不在别的进程或线程里**。它是本进程事件循环里的协程；"直接调它"是协程间调用，隔离靠方法契约（只回计数、不回文本），不靠进程。
2. **run 外拿不到加密对话的真 system**。K_agent / K_conv 只在带钥匙的请求上下文里有。所以 run 外读者读的是 run 内落库的数字，不是重建。
3. **Admin 的对话导出想 1:1 还原当时的模型调用**，事后重跑 Runner 还原不了"当时"（记忆、工具都变了）；能还原的只有当时落盘的请求。
   正确形态是请求日志用 K_conv 加密落盘 + 用户分享诊断包离线解开。

### 模型请求前的上下文拒绝分支

标准后台 run 从数据库分别加载会话 meta 和 canonical 消息。投影入口要以当前
`Session.messages` 为准。有非零摘要边界时，把仅含 meta 的对象交给投影会使
运行期前缀校验返回 `runtime_context_history_changed`。对于实际已经入库的
`isMeta` 用户回执，锚点身份仍参与历史校验，站点文案在持钥投影时才临时附加。

| 位置 | 拒绝或跳过的条件 |
| --- | --- |
| 准入 | 回执未落库、忙或已有挂起请求时等待。缺少回执钥或 Agent 钥时待解锁。会话、Agent、回执锚点、绑定代次或密钥代次不匹配，回执已撤权，或钥匙无法解密时拒绝。 |
| 持久代次 | 会话不存在或不归属当前用户、活跃摘要指针无对应记录、规范历史缺失、代次未写入或并发重试耗尽，均不可采用该代次。 |
| 历史校验 | 身份摘要版本缺身份字段、覆盖前缀有无 ID 的行、准备前后行数不同、摘要前缀或既有尾部身份改变时拒绝未验证的视图。只有前缀已验证才允许重锚尾部，并发更改 canonical 历史须重读。 |
| 代次与形状 | 未知投影策略或 schema、摘要 ID 与代次不一致、摘要检查点覆盖不匹配、尾部边界无效或切开工具调用与结果配对、懒加载尚未准备所需窗口时拒绝。Codex 请求还要求模型 owner 与会话用户一致，投影后的助手行能与 canonical 尾部顺序一一对应。 |
| 加密与授权 | 加密会话缺 K_conv，受保护消息缺运行期 Agent 上下文，或回执、历史消息、摘要的授权范围已改变时拒绝使用该数据。站点文案只附加给匹配锚点且角色为 `user`、`isMeta`、类型为 `task_event` 的文本行；其他消息不会注入文案。续写空白占位只存在于 wire，只有符合续写入口与尾部条件时才加。 |
| 压缩与最终预算 | 保留尾部挤满窗口、工具结果无配对、尾部超过发送安全预算、摘要分片超深或超调用预算、摘要为空或边界切开工具对、压缩后尾部不足、仍超安全线或既未缩小也未达到目标时，拒绝该压缩候选。最终预算如果在取消回补、尝试压缩及允许的裁剪后仍无法验证，阻止主模型请求。手动精确边界的拒绝规则不参与自动回执投影。 |
| 运行计划 | 失效的续跑快照、已失效的 Agent 授权或没有可用模型会在模型前失败。已明确保存的工具续派、回复用户问题与子 Agent 桥接，以及用户打断可以在该步不发主模型请求，按各自的结果结束。 |

回执对应的 run 失败、停止或撤权时，历史与回执接口只暴露固定状态。模型内容、
密钥和错误原文留在原保护边界内。run 终态与站点等待账本状态分别保存。

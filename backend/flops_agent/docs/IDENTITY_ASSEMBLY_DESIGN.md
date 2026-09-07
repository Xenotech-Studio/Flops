# 身份组装 —— 人设与记忆怎么从 Agent 进 LLM 请求

> 台账条目「Agent.compose_request / 多人设 `session.agent`」的设计与迁移记录。
> 2026-07-24 立设计与字节基准（P1）、记忆读侧落地（P2）；2026-09-07 形状重定并落地
> 人设迁位（P3，原 P5 一并收掉）。余 P4（`session.agent`）。

## 定型的形状（2026-09-07）

```
Agent                                  纯提供者：只给「关于自己的文本」与数据
  persona(session, query) -> str       覆写点；默认 return instructions（静态人设）
  recall(session, query)  -> str       覆写点；默认经 Memory seam，失败降级为空串
  tools / model                        数据；Runner 读

Runner.build_request                   唯一造请求的地方（装配：字段、优先级、system 放哪）
  agent_soul   = await agent.persona(...)
  agent_memory = await agent.recall(...)
  system  = self.build_system_prompt(agent_soul, agent_memory)
  messages = _with_system(history, system)      # 新列表；已有 system 合并到它前面，绝不改历史
  tools / model：agent 非 None 时覆盖 runtime 默认；reply_rescue 最后一道

Runner.build_system_prompt(agent_soul, agent_memory) -> str   覆写点：system 的**内容怎么组织**
  默认：人设在前、记忆在后、空段跳过、段间空一行
```

两个覆写点分属两层：`persona()` 在 Agent（"我是谁"随会话变、要从存储读的产品覆写），
`build_system_prompt()` 在 Runner（加平台规则 / 工具简报 / 运行时事实、改分隔的产品覆写）。
「system 怎么组织」与「请求怎么装配」不是一层话题，所以 `build_system_prompt` 单独成方法，
`build_request` 不用碰。

## 为什么 Agent 不吃 request

早先内核是 `Agent.compose_request(request) -> request`：Agent 接过造好的请求把身份
叠上去。问题是**依赖方向**：request dict 是 LLM API 的 wire 形状（`messages[0].role
== "system"`、多条 system 各家 provider 行为不一），这份知识本该只在 Runner；Agent
是"我是谁"，不该知道请求长什么样。`build_request` / `compose_request` 两个近义名字
读者分不清谁造谁改，正是这层错位的症状。改成 **Runner 从 Agent 读、自己写进请求**，
wire 知识只剩一处，Agent 变成纯数据 + 两个文本提供方法，可单测、可换。

## Agent 该管多少

按"这段是关于谁的"归主（Flops 现状的四段）：

| 段 | 内容 | 归属 |
|---|---|---|
| 用户 SOUL、身份衔接 | 这个助手是谁 | Agent `persona()` |
| 记忆段 | 它记得什么 | Agent `recall()`（后端 Memory seam） |
| 平台规则 | 产品是什么、怎么回复 | 产品级常量，不建模为内核概念，`build_system_prompt` 覆写里拼 |
| 工具简报、运行时事实 | 目录、设备、开着的包、日期、激活技能 | Runner 每步状态，`build_system_prompt` 的输入 |

判据不变：**第三方做一个不是 Flops 的 agent 会不会也需要它？** 会才进内核。
"平台规则"不进：第三方要有就塞进自己的 `build_system_prompt`，不需要内核发明名词。

## Flops 落地（P3）

- `FlopsAgent(Agent)`（`conversation_system/flops_memory.py`）覆写 `persona()`：
  按会话绑定 agent 从 `agent:{uid}:{aid}` **动态读 SOUL** 并格式化 + 身份衔接。
  SOUL 与 MEMORY / MEMORY_RECENT / 按日同存一个记忆命名空间、同一套 storage API
  （steward 也读它）——它是记忆系统的一部分，所以人设不是静态 instructions。
- `FlopsMemory.recall()` 仍只返回记忆段；`reference_text`（与运行时简报去重的参照，
  每步变）是产品扩展 kwarg，内核 Memory 签名没有这个槽，Runner 直调 seam 传入。
- `FlopsRunner.build_system_prompt()`：`persona + memory + 平台尾`，段间**无**分隔、不 strip，
  逐字节复现 `prompts.build_chat_system_prompt_content`。平台尾由 `_prepare_step`
  先算好放 `self._platform_tail`。
- 调用点在 `FlopsRunner._prepare_step` 而非基类 `build_request`：产品 `build_request`
  覆写不调 super（system 必须在 dashscope 显式缓存整形**之前**就位于
  `msgs_before_context_cache`）。走的是同一组内核覆写点，只是从产品自己的管线里调。
- `server.py` 装配：`runtime.agent = FlopsAgent(memory=FlopsMemory())`。

## 字节锁

system prompt 每个字节都影响模型行为与 dashscope 缓存命中，所以 P1 先在 golden
harness 加了 system 全文采样（`_SYSTEM_TAP`，12 场景逐字节对拍）。P3 验收：
与干净 HEAD 逐场景 md5 **12/12 相同**。同次发现基准本身陈旧（08-25 录，08-27 起
工具目录文案改过、没重录），随本次重录 —— 与身份组装无关，diff 全是 `/tools/` 行。

## 三个决策点（2026-07-24 拍板）及落法

1. **记忆段位置 → 产品现状即内核默认。** 内核默认"人设、空行、记忆"是给第三方的约定；
   Flops 以自己的字节为准，`FlopsRunner.build_system_prompt` 覆写。
2. **无 K_agent 语义 → 内核照产品。** 降级文案与"拒读防误写"守卫都在
   `agentf_system.storage` 的读取 helper 里，`persona()` / `recall()` 原样调用。
3. **运行时事实 → 内核开扩展点（B）。** 落法比原设想简单：不在 Agent 上开
   `runtime_briefing`，运行时事实就是 `build_system_prompt` 的一个输入（Runner 每步状态）。

## 余项

- **P4 `session.agent`**：bound_agent 解析结果挂 session（per-conversation 身份），
  `Runner.agent` 的会话级优先自动生效。现在 `FlopsAgent` / `FlopsMemory` 从
  `session.meta.bound_agent_id` 自取，功能等价、只是挂载位置未到位。
- `flops_runner.py` 估算预跑（`_estimate…`，约 3480 行）仍直调
  `build_chat_system_prompt_content` 做尺寸预估，与主路径字节同口径；顺手时改走
  `build_system_prompt` 即可退役 prompts 侧那个总组装函数。
- `reference_text` 没有内核槽位：若第三方也需要"记忆与其它段去重"，再考虑给
  `Memory.recall` 加 `context` 参数；现在不投机。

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
- `FlopsRunner.build_system_prompt()`：八段平铺 —— 人设、记忆、平台身份与规则、工具包目录、
  执行端技能、运行时上下文、激活技能（旧版兼容）、回复风格；连接约定与内核默认一致（每段
  strip、空段跳过、段间空一行）。2026-09-07 规范化：此前各段接缝 2~5 个换行不等，规范化
  只动空行不动内容，golden system 基准有意重录。各段输入（包目录 / 运行时字典 / 已开包提示）由 `_prepare_step`
  每步挂到 self；记忆去重参照 = `build_system_prompt("", "")`。prompts.py 只剩各段的
  format 函数；遗留总组装函数仅供 run 外预览/估算路径，待其改走 Runner 后删除。

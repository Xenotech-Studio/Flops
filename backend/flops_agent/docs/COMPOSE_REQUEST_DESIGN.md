# compose_request / 记忆注入 —— 迁移设计（动工前的那份设计）

> 台账条目「Agent.compose_request / 多人设 `session.agent` `[大，先设计]`」要求
> 动前先设计。本文即该设计：现状盘点、目标形态、分阶段迁移与字节锁策略、
> 需要拍板的三个决策点。**本文落库不代表动工** —— 每阶段独立可停。

## 现状（2026-07-24）

- **内核侧机制已存在且被测试覆盖**：`Agent.compose_request(request, session, query)`
  会把人设（instructions）与记忆（`Memory.recall`）合并成**单条 system**（人设在前、
  记忆在后、与既有 system 合并不重复 —— `tests/test_agent.py` 18 项契约）；
  `Runner.build_request` 已在末尾调用它。
- **生产没有走它**：`runtime.agent = _flops_identity()` 只承载记忆 seam；
  `FlopsMemory.recall` 返回空串（占位），于是 compose_request 实际是 no-op。
  真正的 system prompt 由产品 `prompts.py` 手拼：人设、**记忆（soul/memory/
  memory_recent/memory_days，直读 `agent:{uid}:{aid}`）**、工具简报、运行时事实
  （日期/设备/技能 overlay/CoWriter 简报…）全在一个字符串模板里。
- **多人设**：`session.agent` 槽位存在但没人挂；bound_agent 的身份是 prompts.py
  从 `session.meta.bound_agent_id` 自取的。

## 目标形态

```
Runner.build_request
  └─ agent.compose_request(request)          # ← 唯一的身份组装点
        ├─ instructions   ← 产品人设模板（迁入 Agent 或宿主 Agent 子类）
        ├─ memory.recall  ← FlopsMemory 真读 agent 记忆（K_agent 经 contextvar）
        └─ 合并单条 system（人设在前、记忆在后 —— 内核既定契约）
prompts.py 只剩「运行时事实简报」（工具/设备/技能/CoWriter —— 每轮变的部分），
以 request 前处理或 compose_request 的宿主扩展点注入。
session.agent 挂 per-conversation bound agent（Runner.agent 已定义会话级优先）。
```

判据回看：「agent 有记忆、记忆参与 prompt 构建、回合后更新记忆」是机制（内核）；
「记忆存哪个 key、prompt 模板长什么样」是策略（产品）。回合后更新已迁完
（`finalize → schedule_remember → memory steward`），**这场战役迁的是"读侧"**。

## 为什么是"大"：字节锁

system prompt 的每个字节都影响模型行为与 dashscope 显式缓存命中。迁移必须
**先立字节基准**：golden harness 增加 system prompt 全文采样（现有 `_FRAME_TAP`
只锁 SSE 帧），每阶段结束 diff 必须为空才能进下一阶段。

## 分阶段（每阶段独立可停、可回退）

1. **P1 字节基准**：golden 增 system prompt 采样断言（纯测试侧，零行为变化）。
2. **P2 recall 落地（读侧不换位）**：`FlopsMemory.recall` 真读记忆并返回**与
   prompts.py 现拼结果逐字节相同**的记忆段；prompts.py 同步**停读**记忆存储
   （防双注入）——组装位置不变，只换数据来源。风险点：K_agent contextvar 在
   compose_request 调用时机是否已就位（内核 build_request 在 run 内，contextvar
   已设 ✓）；加密 agent 缺 K_agent 时的降级文案要与现状逐字一致。
3. **P3 人设迁位**：instructions 从 prompts.py 模板迁入宿主 Agent 工厂；
   compose_request 开始产出真正的 system；prompts.py 对应段删除。字节锁验收。
4. **P4 session.agent**：bound_agent 解析结果挂 `session.agent`（per-conversation
   身份），`Runner.agent` 的会话级优先自动生效；多人设从此是会话属性而非进程属性。
5. **P5 运行时事实**：拍板后决定去留（见决策点 3）。

## 需要拍板的三个决策点

1. **记忆段在 system 中的位置**：内核契约"人设在前、记忆在后"与 prompts.py 现在
   的段落顺序是否一致？不一致时以谁为准（改内核契约 vs 改产品模板 —— 后者动字节）。
2. **加密 agent 无 K_agent 的语义**：现状 prompts.py 有降级路径；recall 迁移后
   降级文案与"拒读防误写"（`_refuse_if_encrypted_no_kagent`）要不要一并收进
   FlopsMemory。
3. **运行时事实简报的归属**：它每轮都变（设备在线态、技能 overlay），不属于
   "身份"。留 prompts.py（compose_request 之外）最省；但若要让第三方获得同款
   能力，可考虑内核加 `compose_request` 的 `runtime_briefing` 扩展点。

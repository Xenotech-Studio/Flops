# 调用户使用数据：作为 coding agent 的工作手册

加密体系上线（2026-05 起）后，server 端不再持有任何能解开用户内容的钥匙——boss 私钥
也明确不在生产 server 上（[`docs/devdoc/tier3-recovery-sop.md`](tier3-recovery-sop.md)）。所以"直接 SSH 上 server
抓 Redis 看消息"这条路对加密对话已经走不通。

本 doc 给出新的工作流：**默认只能看 metadata，碰到需要看内容的 bug → 走"用户授权诊断 blob"流程**。

> 适用对象：跨 session 的 coding agent（我未来的 self）+ 想理解整套数据可见性边界的开发者。
> 加密 schema 仍在迭代，遇到字段对不上以现在的代码为准（搜 `_ENCRYPTED_FIELDS` 即可）。
> 上次 review：2026-05-21（0.1.5 加密体系全栈上线 + 0.1.6 印象段补加密）。

---

## 哪些字段加密 / 哪些明文

| 字段 | 物理位置 | 状态 | server / 我能看到吗 |
|---|---|---|---|
| 消息 `content` / `reasoning_content` / `reasoning_seconds` / `tool_calls` | `conversation:{uid}:{cid}` 的 `messages[]` | `*_ciphertext` (K_conv) | ❌ |
| 对话 `title` | `conversation:{uid}:{cid}` 顶层 | `title_ciphertext` (K_conv) | ❌ |
| 对话印象 `memory_impressions[].summary` | `conversation:{uid}:{cid}` 顶层 | `summary_ciphertext` (K_agent) | ❌ |
| agent `soul` / `memory` / `memory_recent` / `memory_days` / `conversation_impressions` | `agent:{uid}:{aid}` | `*_ciphertext` (K_agent) | ❌ |
| conv metadata（id / created_at / updated_at / bound_agent_id / message_count / `encrypted` flag / `flowtask_*` / `cowriter_*` / `client_context`）| 顶层 | 明文 | ✅ |
| 每条 message metadata（id / role / timestamp / tool_call_id / tool name）| `messages[]` 顶层 | 明文 | ✅ |
| agent metadata（agent_id / display_name / call_name / encrypted / version / created_at / updated_at / `k_agent_blob`）| `agent:{uid}:{aid}` 顶层 | 明文 | ✅ |
| memory_impressions 段的 `segment_id / started_at / ended_at / calendar_day` | `memory_impressions[]` 顶层 | 明文 | ✅ |
| 包装钥匙：`k_user_blob` / `k_conv_blob` / `k_agent_blob` | 用户 record / conv record / agent record | base64 envelope | ✅ 但 server 没 K_user → 解不开 |
| Redis SET / 索引 / 各种 session / state key | 各处 | 明文 | ✅ |

> 字段定义权威源：
> - 消息字段：[`backend/agent/conversation_system/message_crypto.py`](../../backend/agent/conversation_system/message_crypto.py)
> - agent 字段：[`backend/agent/identity_system/crypto.py`](../../backend/agent/identity_system/crypto.py)
> - title：[`backend/agent/conversation_system/store.py`](../../backend/agent/conversation_system/store.py) `_encrypt_conv_meta_string_field`
> - 印象段：[`backend/agent/identity_system/storage.py`](../../backend/agent/identity_system/storage.py) `_encrypt_impression_segments_inplace`
> - K_user / K_conv / K_agent 的派生与包装：[`docs/devdoc/ENCRYPTION.md`](ENCRYPTION.md)

---

## 能做的诊断（不需要用户授权）

只看 metadata 就能回答的问题：

- "用户在对话 X 有没有真的发出第 N 条消息" — 看 `messages[]` 长度 + 每条 timestamp
- "这个对话什么时候建的、绑哪个 agent、是不是加密的、key blob 在不在"
- "memory_steward 有没有真的写印象段" — 看 `memory_impressions[]` 段数 + segment_id + calendar_day（**段里写了什么看不到**）
- "工具调用是不是真发生、顺序对不对" — 看 `tool_calls[].id` + `.function.name` + 顺序（**入参出参看不到**）
- "agent 是不是加密的、k_agent_blob 在不在、agent_profile 显示名是啥"
- chat_v2 在跑没在跑、有没有 stuck run（`active_chat_v2_run_id`）
- 跨 session 的状态（session token、recovery 状态、min version gate 等）

实操：

```bash
# Flops 用户池在 db=7
redis-cli -n 7 GET "conversation:{uid}:{cid}" | jq .
redis-cli -n 7 GET "agent:{uid}:{aid}" | jq .
redis-cli -n 7 SMEMBERS "user_agents:{uid}"
```

---

## 做不到的诊断（需要用户授权诊断 blob）

排查加密会话或 Agent 的原文需要用户授权。服务端在授权请求范围内可临时使用对应密钥，离线排查使用用户导出的诊断包。

### 流程

1. **让用户在 Web 端打开问题对话** → 点 header 标题打开「对话信息」modal → 滚到底部「诊断资料」区
2. 用户决定要不要**勾选「也包含 agent 记忆」**（K_agent 授权范围 = 该 agent 在所有对话里的记忆，比单对话大）
3. 用户点「复制诊断资料」→ 剪贴板里得到 `flops-diag:v1:<base64-json>` 字符串
4. 用户通过仅授权排障人员可访问的渠道发送诊断包。Base64 只是编码，收到包的人可提取密钥。
5. 开发者拿到 blob 后在**自己机器**上跑：

   ```bash
   python scripts/dev_decrypt_diag.py < ./conversation.diag
   # 包含了 Agent 密钥时可选：
   python scripts/dev_decrypt_diag.py --with-agent < ./conversation.diag
   ```

   - 默认 Redis 是 `redis://localhost:6379/7`（开发机本地的 Flops db）；线上可 `--redis-url=redis://...` 覆盖
   - 默认人读输出（按消息顺序打印 + 印象段）；`--json` 输出完整结构
   - `--with-agent` 才会顺带 dump agent record（前提是 blob 含 `k_agent_b64`）

### blob 格式（schema_version = 1）

```json
{
  "schema_version": 1,
  "conv_id": "uuid",
  "user_id": "uid",
  "bound_agent_id": "aid|null",
  "k_conv_b64": "...",     // 仅加密对话才有；明文对话省略
  "k_agent_b64": "...",    // 仅当用户勾选且 agent 加密才有
  "exported_at": "ISO"
}
```

前缀 `flops-diag:v1:`，base64 之后整个 JSON。

**明文对话也能复制** —— blob 里只有定位信息（conv_id + user_id + bound_agent_id），方便开发者
直接 `redis-cli GET conversation:{uid}:{cid}` 拉到内容；没有钥匙，因为明文对话本来就不需要解密。
脚本看到没 `k_conv_b64` 会自动跳过 messages / title 的解密，直接返回 server 端存的明文。

### 离线解密失败摘要

从服务端 `logs/failed-compaction-summaries.jsonl` 按 `request_id` 或 `task_id` 取一条
带 `failed_summary_ciphertext` 的记录，存成单行文件。用户从同一个加密对话导出诊断包，经授权
传给排障人员。将包保存在本地权限为 0600 的临时文件，通过 stdin 送给解密工具：

```bash
python scripts/dev_decrypt_diag.py --failed-summary-log ./failure.log < ./conversation.diag
```

此模式不连接 Redis 或 SQLite，标准输出是解出的候选摘要。加 `--json` 可同时输出任务 ID。
仅需 K_conv，导出时无需选择包含 Agent 记忆。日志里只有密文和关联元数据，诊断包本身包含密钥，
不能当作普通日志或附件转发。无密钥或无候选的任务只能查看结构化诊断，事后提供诊断包无法补采。
旧失败记录也不回填。

### 逐轮回复建议

桌面端消息详情的「整轮」末尾会显示独立的「回复建议」卡片。它不计入主循环的调用次数或
用量合计。卡片只显示已报告的用量及白名单参数，不记录请求体、
响应原文、推理内容或工具参数。
建议在主回复结束后异步运行，沿用正常模型请求的超时配置和流重试策略。打开的整轮卡片通过收件箱事件刷新。
正常结束的工具回合及仍在等待后台任务的回合也调用模型。后台状态只作为模型判断的上下文。
Codex 推荐复用正常调用的输入前缀、会话缓存键及本地函数定义顺序，再追加建议工具和任务。工具选择固定为
`recommend_replies`，建议流程不派发工具。缓存读写量以供应商返回为准，缺少缓存读量时显示「未知」。
对话开启请求原文记录时，推荐的最终供应商 HTTP 请求单独归档为 `reply_recommendation`。用同一 run ID
和主请求配对，可在现有记录接口读取。响应仅保存状态、耗时及已返回的用量摘要。加密对话的推荐使用 K_conv
密文，普通对话绑定加密 Agent 则以当前绑定代次和 run 派生的 Agent 密钥加密。导出重新检查授权，
本机 Core 用当前 Agent 密钥解密。
已排定的请求可在结果到达前查看。旧轮生成的建议只在该轮仍是当前对话尾部时出现在输入区，完成的结果仍可归档。
归档为空时，桌面端只提示暂无记录，无法据此判断是否曾请求模型。

新生成的记录按源 run 和 assistant 消息版本写入 SQLite 的
`conversation_reply_recommendations`；`option_count` 是最终生成并归档的选项数，
`details.outcome=ready` 表示已生成，当前输入区是否曾展示要看当时的对话尾部。字段可直接用于按对话统计，
不必读取选项或对话正文。没有历史回填；未调度、未启动、进程中断或持久化失败的任务不保证有记录。
归档不受 composer 的 600 秒 TTL 限制。删除源消息、修改其内容版本、删除对话或切换对话加密状态都会清理相关归档。

桌面端「复制诊断资料」需要显式勾选「也包含逐轮回复建议记录」。导出仅包含当前所有者有权读取
的记录；普通选项为明文，加密对话选项保持 K_conv 密文，普通对话绑定加密 Agent 的选项保持
作用域密文且读取时重新检查绑定与密钥版本。若没有同时授权导出该 Agent 的密钥，离线结果仍能
看到选项数，但无法解密选项。已经分享出去的包不能撤回，勿贴到聊天、工单或日志。

```bash
python scripts/dev_decrypt_diag.py --reply-recommendations < ./conversation.diag
```

此模式不访问 Redis 或 SQLite，不解密聊天正文，只输出包内逐轮调用摘要、选项数和可解密的选项。

### 安全约束（强约束，不要省事）

- **不要把 blob 复制粘贴到 LLM / IDE 对话**——会被缓存 / 上行到第三方
- 拿到 blob 后**就地用、用完删**；不要塞到长期日志 / git / issue body 里
- 解出的明文 dump 当 sensitive 看待——别 copy 出去
- blob **不可撤销**：K_conv / K_agent 是 long-lived，鲜度只受用户改密时 envelope rotation 限制。用户已经被告知"导出后不可撤回"，开发者别让钥匙到处流
- 拿不到 blob 就不要去试图绕过加密；硬要看原文 = 漏洞

---

## 兜底姿势 / 反模式

- 想看老明文对话 → 直接 `redis-cli GET` 还能看（兼容性还在）；新对话默认加密，肉眼诊断窗口越来越窄
- 想看用户的中长期记忆但不想要 conv 内容 → 用户在「设置」可以看自己的 agent 记忆并截图给开发者
- **永远不要**在生产 server 上跑 Tier 3 工具（`scripts/tier3_recover.py`）——只在隔离设备
- **永远不要**假设"我登上 server 就能看到任何明文"——加密之后没这码事；想看就走 blob
- 移动端暂不提供「复制诊断资料」；可用同账号在 Web 或桌面端打开该对话。逐轮回复建议导出使用桌面端。
- 服务端 hot reload（[docs/devdoc/HOT-RELOAD-RESILIENCE.md](HOT-RELOAD-RESILIENCE.md)）：改完代码即上线；崩溃看 supervisor / journal，不需要 restart 重连

---

## 跟其他文档的关系

- [`docs/devdoc/ENCRYPTION.md`](ENCRYPTION.md) — 加密体系整体说明，schema / key 派生权威源
- [`docs/devdoc/tier3-recovery-sop.md`](tier3-recovery-sop.md) — 用户忘密码 / 没有 trusted device 时的 boss 私钥应急恢复（**与本 doc 正交**：那个是把 K_user 解出来给用户用，不是把数据解出来给开发者看）
- [`docs/devdoc/MEMORY_SYSTEM_TECH.md`](MEMORY_SYSTEM_TECH.md) — agent 记忆模型（哪些字段、什么时候写）
- [`backend/min_supported_versions.json`](../../backend/min_supported_versions.json) — 客户端最低版本网关；charset 越来越窄、bug 越来越多发的源
